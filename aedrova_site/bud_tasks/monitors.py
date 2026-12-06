"""Durable Bud monitors: daily updates with a schedule, and one claimed run per local date."""

import json
import logging
import time
from uuid import uuid4

from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from aedrova_site.bud_tasks import schedule
from aedrova_site.credential_patterns import credential_rules
from aedrova_site.store import Denied

GOALS_LIMIT = 500
MAX_SOURCES = 8
PROVIDER_LIMIT = 40
RESOURCE_LIMIT = 200
REASON_LIMIT = 300
STATUS_LIMIT = 40
RAN = ("created", "posted")  # a recorded run with these statuses had its update
MAX_SKIPPED_DATES = 3
EDITABLE = ("goals", "sources", "local_time", "tz", "days")
SCHEDULE_FIELDS = ("local_time", "tz", "days")
LOG = logging.getLogger("aedrova.bud_monitors")
# One daily update per Bud and person. Bud ids are UUIDs, unique across workspaces.
UNIQUE = "CREATE UNIQUE INDEX IF NOT EXISTS bud_monitors_one ON bud_monitors(dot, owner)"
DUPLICATES = (
    "SELECT COUNT(*) FROM (SELECT 1 FROM bud_monitors GROUP BY dot, owner HAVING COUNT(*)>1) d"
)


ADMIN_STOP_ONLY = "Only the person who set this up can change it."


def _stop_only(monitor, user, enabled, fields):
    """An admin acting on someone else's daily update may only turn it off (or delete it)."""
    if monitor["owner"] != user and (fields or enabled is not False):
        raise Denied(ADMIN_STOP_ONLY)


class MonitorExists(Exception):
    """This person already has a daily update for this Bud; ``id`` is that one."""

    def __init__(self, monitor_id):
        super().__init__("This Bud already has a daily update. Edit it instead.")
        self.id = monitor_id


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS bud_monitors (
        id TEXT PRIMARY KEY, workspace TEXT NOT NULL, dot TEXT NOT NULL, owner TEXT NOT NULL,
        goals TEXT NOT NULL, sources TEXT NOT NULL, days TEXT NOT NULL,
        local_time TEXT NOT NULL, tz TEXT NOT NULL, enabled INTEGER NOT NULL DEFAULT 1,
        next_run BIGINT NOT NULL, last_local_date TEXT, last_task TEXT, last_status TEXT,
        paused_reason TEXT, billing_workspace TEXT NOT NULL,
        created BIGINT NOT NULL, updated BIGINT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS bud_monitor_runs (
        monitor_id TEXT NOT NULL, local_date TEXT NOT NULL, scheduled BIGINT NOT NULL,
        created BIGINT NOT NULL, task_id TEXT, PRIMARY KEY (monitor_id, local_date))""",
    "CREATE INDEX IF NOT EXISTS bud_monitors_due ON bud_monitors(enabled,next_run)",
    "CREATE INDEX IF NOT EXISTS bud_monitors_owner ON bud_monitors(workspace,owner,created)",
]
COLUMNS = (
    "id, workspace, dot, owner, goals, sources, days, local_time, tz, enabled, next_run, "
    "last_local_date, last_task, last_status, paused_reason, billing_workspace, created, updated"
)


def _goals(goals):
    if not isinstance(goals, str) or not goals.strip():
        raise ValueError("Say what the daily update should cover.")
    goals = goals.strip()
    if len(goals) > GOALS_LIMIT:
        raise ValueError(f"Keep the goals under {GOALS_LIMIT} characters.")
    return goals


def _sources(sources):
    """Shape-only check; the API checks sources against the caller's live connections."""
    if not isinstance(sources, list):
        raise ValueError("Sources must be a list.")
    if len(sources) > MAX_SOURCES:
        raise ValueError(f"Choose up to {MAX_SOURCES} sources.")
    cleaned, seen = [], set()
    for source in sources:
        if not isinstance(source, dict) or set(source) != {"provider", "resource"}:
            raise ValueError("Each source has only a provider and a resource.")
        provider, resource = source["provider"], source["resource"]
        if not isinstance(provider, str) or not provider or len(provider) > PROVIDER_LIMIT:
            raise ValueError("Each source needs a provider.")
        if not isinstance(resource, str) or not resource or len(resource) > RESOURCE_LIMIT:
            raise ValueError("Each source needs a resource.")
        if (provider, resource) in seen:
            raise ValueError("Each source can be chosen once.")
        seen.add((provider, resource))
        cleaned.append({"provider": provider, "resource": resource})
    return cleaned


def _check(field, value):
    """The validated value of an editable field, or ValueError."""
    if field == "goals":
        return _goals(value)
    if field == "sources":
        return _sources(value)
    if field == "local_time":
        schedule.parse_time(value)
        return value
    if field == "tz":
        schedule.zone(value)
        return value
    if field == "days":
        return schedule.check_days(value)
    raise ValueError(f"A monitor has no field {field}.")


def _refuse_credentials(goals, sources):
    data = json.dumps({"goals": goals, "sources": sources}, ensure_ascii=False)
    if credential_rules(data.encode()):
        raise Denied("Monitor goals and sources cannot contain credentials.")


def _monitor(row):
    monitor = dict(row)
    monitor["sources"] = json.loads(monitor["sources"])
    monitor["enabled"] = bool(monitor["enabled"])
    return monitor


def _short(value, limit, name):
    if value is not None and (not isinstance(value, str) or len(value) > limit):
        raise ValueError(f"A monitor's {name} is too long.")
    return value


class MonitorStore:
    def __init__(self, store, *, clock=time.time):
        self.store, self.clock = store, clock
        with store.tx() as db:
            if self.postgres:
                db.execute(text("SELECT pg_advisory_xact_lock(73114021)"))
            for statement in SCHEMA:
                db.execute(text(statement))
            runs = {column["name"] for column in inspect(db).get_columns("bud_monitor_runs")}
            if "task_id" not in runs:  # the task a claimed run created, once it exists
                db.execute(text("ALTER TABLE bud_monitor_runs ADD COLUMN task_id TEXT"))
            # Rows saved before the rule may repeat a (Bud, person): keep them all and skip the
            # index rather than delete anyone's daily update or fail startup.
            duplicates = db.execute(text(DUPLICATES)).scalar()
            if duplicates:
                LOG.warning(
                    "Bud monitors: %d duplicate (Bud, person) pairs; one-per-Bud index not created",
                    duplicates,
                )
            else:
                db.execute(text(UNIQUE))

    @property
    def postgres(self):
        return self.store.engine.dialect.name == "postgresql"

    def now(self):
        return int(self.clock())

    def _next(self, monitor, after):
        run = schedule.next_run(monitor["local_time"], monitor["tz"], monitor["days"], after)
        return int(run.timestamp())

    def _next_open(self, db, monitor, after):
        """The next run whose local date has not already had its update.

        After today's run, moving the time later or changing the timezone could land on a
        date that already ran: that run would be refused, so the schedule would show a time
        that never posts. A date counts as done when it has a claimed run, or when it is on
        or before the last recorded date and that run created its task."""
        done_through = None
        if monitor.get("last_status") in RAN and monitor.get("last_local_date"):
            done_through = monitor["last_local_date"]
        run = self._next(monitor, after)
        for _ in range(MAX_SKIPPED_DATES):
            date = schedule.local_date(run, monitor["tz"])
            claimed = db.execute(
                text("SELECT 1 FROM bud_monitor_runs WHERE monitor_id=:m AND local_date=:d"),
                {"m": monitor["id"], "d": date},
            ).first()
            if claimed is None and (done_through is None or date > done_through):
                return run
            run = self._next(monitor, run)
        return run

    def _get(self, db, monitor_id, *, lock=False):
        suffix = " FOR UPDATE" if lock and self.postgres else ""
        row = (
            db.execute(
                text(f"SELECT {COLUMNS} FROM bud_monitors WHERE id=:id" + suffix),
                {"id": monitor_id},
            )
            .mappings()
            .first()
        )
        if row is None:
            raise LookupError("That daily update no longer exists.")
        return _monitor(row)

    def _owned(self, db, monitor_id, user, is_admin):
        monitor = self._get(db, monitor_id, lock=True)
        if monitor["owner"] != user and not is_admin:
            raise Denied("Only the person who set up this daily update can change it.")
        return monitor

    def _set(self, db, monitor_id, **fields):
        values = {"id": monitor_id, "updated": self.now(), **fields}
        assignments = ", ".join(f"{key}=:{key}" for key in values if key != "id")
        db.execute(text(f"UPDATE bud_monitors SET {assignments} WHERE id=:id"), values)
        return self._get(db, monitor_id)

    def create(
        self,
        workspace,
        dot,
        owner,
        goals,
        sources,
        local_time,
        tz,
        days="daily",
        *,
        billing_workspace,
    ):
        """A new enabled monitor; ``billing_workspace`` pays for its background runs."""
        fields = {
            field: _check(field, value)
            for field, value in zip(EDITABLE, (goals, sources, local_time, tz, days), strict=True)
        }
        _refuse_credentials(fields["goals"], fields["sources"])
        now = self.now()
        values = dict(
            id=str(uuid4()),
            workspace=workspace,
            dot=dot,
            owner=owner,
            billing_workspace=billing_workspace,
            **fields,
            next_run=self._next(fields, now),
            created=now,
            updated=now,
        )
        values["sources"] = json.dumps(fields["sources"], ensure_ascii=False)
        try:
            with self.store.tx() as db:
                return self._insert(db, values)
        except IntegrityError:
            existing = self.existing(dot, owner)
            if existing is None:
                raise
            raise MonitorExists(existing) from None

    def existing(self, dot, owner):
        """The id of this person's daily update for this Bud, or None."""
        with self.store.tx(write=False) as db:
            return db.execute(
                text("SELECT id FROM bud_monitors WHERE dot=:d AND owner=:o ORDER BY created, id"),
                {"d": dot, "o": owner},
            ).scalar()

    def _insert(self, db, values):
        db.execute(
            text(
                "INSERT INTO bud_monitors (id, workspace, dot, owner, goals, sources, days, "
                "local_time, tz, enabled, next_run, billing_workspace, created, updated) "
                "VALUES (:id, :workspace, :dot, :owner, :goals, :sources, :days, "
                ":local_time, :tz, 1, :next_run, :billing_workspace, :created, :updated)"
            ),
            values,
        )
        return self._get(db, values["id"])

    def get(self, monitor_id):
        with self.store.tx(write=False) as db:
            return self._get(db, monitor_id)

    def listing(self, workspace, user, *, everyone=False, dot=None, limit=50):
        """The user's monitors in a workspace, or every one there when ``everyone`` (admins)."""
        query = f"SELECT {COLUMNS} FROM bud_monitors WHERE workspace=:w"
        params = {"w": workspace, "limit": max(1, min(int(limit), 200))}
        if not everyone:
            query += " AND owner=:u"
            params["u"] = user
        if dot is not None:
            query += " AND dot=:dot"
            params["dot"] = dot
        query += " ORDER BY created DESC, id LIMIT :limit"
        with self.store.tx(write=False) as db:
            return [_monitor(row) for row in db.execute(text(query), params).mappings()]

    def update(self, monitor_id, user, *, is_admin=False, enabled=None, **fields):
        """Change goals, sources, local_time, tz or days, and turn the monitor on or off, in
        one transaction: if any part fails nothing is saved.

        A schedule change recomputes ``next_run`` from now; other changes keep it. ``enabled``
        works as in ``set_enabled``: turning on a monitor that is off or paused clears the pause
        and schedules from now."""
        if enabled is not None and not isinstance(enabled, bool):
            raise ValueError("Enabled must be true or false.")
        checked = {field: _check(field, value) for field, value in fields.items()}
        with self.store.tx() as db:
            monitor = self._owned(db, monitor_id, user, is_admin)
            _stop_only(monitor, user, enabled, checked)
            merged = {**monitor, **checked}
            _refuse_credentials(merged["goals"], merged["sources"])
            changes = dict(checked)
            if "sources" in changes:
                changes["sources"] = json.dumps(changes["sources"], ensure_ascii=False)
            reschedule = any(merged[f] != monitor[f] for f in SCHEDULE_FIELDS)
            if enabled is False:
                changes["enabled"] = 0
            elif enabled and (not monitor["enabled"] or monitor["paused_reason"] is not None):
                changes.update(enabled=1, paused_reason=None)
                reschedule = True
            if reschedule:
                changes["next_run"] = self._next_open(db, merged, self.now())
            if not changes:
                return monitor
            return self._set(db, monitor_id, **changes)

    def set_enabled(self, monitor_id, user, enabled, *, is_admin=False):
        """Turn a monitor off, or back on: that clears any pause and schedules from now.

        Turning on a monitor that is already on and not paused changes nothing."""
        with self.store.tx() as db:
            monitor = self._owned(db, monitor_id, user, is_admin)
            _stop_only(monitor, user, bool(enabled), {})
            if not enabled:
                return self._set(db, monitor_id, enabled=0)
            if monitor["enabled"] and monitor["paused_reason"] is None:
                return monitor  # already active: keep the run that is scheduled
            return self._set(
                db,
                monitor_id,
                enabled=1,
                paused_reason=None,
                next_run=self._next_open(db, monitor, self.now()),
            )

    def delete(self, monitor_id, user, *, is_admin=False):
        """Remove the monitor and its run claims; returns it so callers can cancel its tasks."""
        with self.store.tx() as db:
            monitor = self._owned(db, monitor_id, user, is_admin)
            db.execute(
                text("DELETE FROM bud_monitor_runs WHERE monitor_id=:id"), {"id": monitor_id}
            )
            db.execute(text("DELETE FROM bud_monitors WHERE id=:id"), {"id": monitor_id})
            return monitor

    def due(self, now, limit=20):
        """Enabled, unpaused monitors whose next run is at or before ``now``, oldest first."""
        now = int(schedule.as_utc(now).timestamp())
        with self.store.tx(write=False) as db:
            rows = db.execute(
                text(
                    f"SELECT {COLUMNS} FROM bud_monitors WHERE enabled=1 AND paused_reason IS "
                    "NULL AND next_run<=:now ORDER BY next_run, id LIMIT :limit"
                ),
                {"now": now, "limit": max(1, min(int(limit), 200))},
            ).mappings()
            return [_monitor(row) for row in rows]

    def claim_run(self, monitor_id, local_date, scheduled_utc):
        """True for the one caller that claims (monitor, local date); False for everyone else.

        A monitor that is disabled, paused or deleted cannot be claimed."""
        scheduled = int(schedule.as_utc(scheduled_utc).timestamp())
        with self.store.tx() as db:
            inserted = db.execute(
                text(
                    "INSERT INTO bud_monitor_runs (monitor_id, local_date, scheduled, created) "
                    "SELECT :m, :d, :s, :now WHERE EXISTS (SELECT 1 FROM bud_monitors "
                    "WHERE id=:m AND enabled=1 AND paused_reason IS NULL) "
                    "ON CONFLICT (monitor_id, local_date) DO NOTHING"
                ),
                {"m": monitor_id, "d": local_date, "s": scheduled, "now": self.now()},
            ).rowcount
        return inserted == 1

    def open_claim(self, monitor_id, local_date):
        """True when (monitor, local date) was claimed but no task was recorded for it, and the
        monitor is still on: a worker died between claiming and creating the task."""
        with self.store.tx(write=False) as db:
            row = db.execute(
                text(
                    "SELECT 1 FROM bud_monitor_runs WHERE monitor_id=:m AND local_date=:d AND "
                    "task_id IS NULL AND EXISTS (SELECT 1 FROM bud_monitors WHERE id=:m AND "
                    "enabled=1 AND paused_reason IS NULL)"
                ),
                {"m": monitor_id, "d": local_date},
            ).first()
        return row is not None

    def advance(self, monitor_id, after, *, expected, status=None, local_date=None, task_id=None):
        """Move ``next_run`` past the run at ``expected`` (the next_run the caller acted on).

        The new run is the first one strictly after both ``after`` and ``expected``. If
        ``next_run`` is no longer ``expected`` (another worker advanced it, or the schedule
        changed), nothing changes and the current monitor is returned. ``status``,
        ``local_date`` and ``task_id`` record the run just handled, when given."""
        after = int(schedule.as_utc(after).timestamp())
        expected = int(schedule.as_utc(expected).timestamp())
        fields = {}
        if status is not None:
            fields["last_status"] = _short(status, STATUS_LIMIT, "status")
        if local_date is not None:
            fields["last_local_date"] = _short(local_date, 10, "date")
        if task_id is not None:
            fields["last_task"] = task_id
        with self.store.tx() as db:
            monitor = self._get(db, monitor_id, lock=True)
            if monitor["next_run"] != expected:
                return monitor
            values = {
                "id": monitor_id,
                "expected": expected,
                "updated": self.now(),
                "next_run": self._next(monitor, max(after, expected)),
                **fields,
            }
            assignments = ", ".join(
                f"{key}=:{key}" for key in values if key not in ("id", "expected")
            )
            db.execute(
                text(f"UPDATE bud_monitors SET {assignments} WHERE id=:id AND next_run=:expected"),
                values,
            )
            return self._get(db, monitor_id)

    def record_run(self, monitor_id, local_date, *, status, task_id=None):
        """Record the outcome of the run for ``local_date`` without touching ``next_run``.

        Used by the worker that won the claim, since another worker may already have
        advanced the monitor. An older date never overwrites a newer one."""
        values = {
            "id": monitor_id,
            "date": _short(local_date, 10, "date"),
            "status": _short(status, STATUS_LIMIT, "status"),
            "task": task_id,
            "updated": self.now(),
        }
        with self.store.tx() as db:
            db.execute(
                text(
                    "UPDATE bud_monitors SET last_status=:status, last_local_date=:date, "
                    "last_task=:task, updated=:updated WHERE id=:id AND "
                    "(last_local_date IS NULL OR last_local_date<=:date)"
                ),
                values,
            )
            if task_id is not None:  # the claim now has its task: no one recreates it
                db.execute(
                    text(
                        "UPDATE bud_monitor_runs SET task_id=:task WHERE monitor_id=:id AND "
                        "local_date=:date AND task_id IS NULL"
                    ),
                    values,
                )
            return self._get(db, monitor_id)

    def pause(self, monitor_id, reason):
        """Stop runs with a plain reason the owner sees; turning it back on clears it."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("A pause needs a reason.")
        reason = _short(reason.strip(), REASON_LIMIT, "reason")
        with self.store.tx() as db:
            self._get(db, monitor_id, lock=True)
            return self._set(db, monitor_id, paused_reason=reason)
