"""The device channel: browser steps a Bud task asks the person's own desktop app to run.

A step belongs to the person who assigned its task. Only that person's signed-in desktop can
claim it, one device at a time under a lease, and only the claiming device can send its result,
once. The browser rules themselves (private addresses, passwords, risky clicks) stay on the
desktop; here only the shape of a step is checked. Arguments and results are never logged.
"""

import json
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4

from sqlalchemy import inspect, text

from aedrova_site.bud_tasks.store import TERMINAL
from aedrova_site.credential_patterns import credential_rules
from aedrova_site.store import Denied

ACTIONS = {"open", "read", "screenshot", "scroll", "back", "wait", "click", "type", "press"}
# The arguments each action takes; every one listed is required and no other key is allowed.
ARGS = {
    "open": {"url"},
    "read": set(),
    "screenshot": set(),
    "scroll": {"direction"},
    "back": set(),
    "wait": {"seconds"},
    "click": {"ref"},
    "type": {"ref", "text"},
    "press": {"text"},  # the key to press, e.g. "Enter"
}
URL_LIMIT = 2000
REF_LIMIT = 200
TEXT_LIMIT = 500
KEY_LIMIT = 200
RESULT_LIMIT = 12_000
TRUNCATED = "\n[Result shortened]"
STEP_AGE = 600  # a step not finished within 10 minutes expires
LEASE = 120
DESKTOP_LEASE = 180  # 120 seconds to act, plus delivery time in both directions
INTERACTIONS = "('click','type','press')"
UNCERTAIN = "The browser did not confirm this action. Check what happened before trying again."
MIN_LEASE = 10  # a step with less time than this left before it expires is not handed out
MAX_WORKSPACES = 20
ONLINE = 90
OPEN = ("pending", "claimed")
DEVICE_ID = re.compile(r"[A-Za-z0-9_-]{8,64}")
NOT_YOURS = "This step is no longer yours to finish."
NOT_ASSIGNER = "Only the person who assigned this task can use their browser for it."

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS bud_devices (
        user_id TEXT NOT NULL, device_id TEXT NOT NULL, last_seen BIGINT NOT NULL,
        PRIMARY KEY (user_id, device_id))""",
    """CREATE TABLE IF NOT EXISTS bud_device_steps (
        id TEXT PRIMARY KEY, task TEXT NOT NULL, workspace TEXT NOT NULL,
        user_id TEXT NOT NULL, seq INTEGER NOT NULL, step_key TEXT NOT NULL,
        action TEXT NOT NULL, args TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
        result TEXT, claimed_by TEXT, claimed_until BIGINT,
        created BIGINT NOT NULL, updated BIGINT NOT NULL)""",
    "CREATE UNIQUE INDEX IF NOT EXISTS bud_device_steps_key ON bud_device_steps(task,step_key)",
    "CREATE INDEX IF NOT EXISTS bud_device_steps_claim ON bud_device_steps(user_id,state,created)",
    "CREATE INDEX IF NOT EXISTS bud_device_steps_open ON bud_device_steps(state,created)",
]
COLUMNS = (
    "id, task, workspace, user_id, seq, step_key, action, args, state, result, claimed_by, "
    "claimed_until, created, updated"
)


def device_id(value):
    if not isinstance(value, str) or not DEVICE_ID.fullmatch(value):
        raise ValueError("A device id is 8 to 64 letters, digits, '-' or '_'.")
    return value


def _url(value):
    if not isinstance(value, str) or not value or len(value) > URL_LIMIT:
        raise ValueError(f"A web address is up to {URL_LIMIT} characters.")
    if any(ord(char) < 32 or ord(char) == 127 or char.isspace() or char == "\\" for char in value):
        raise ValueError("That is not a web address.")
    try:
        parts = urlsplit(value)
        host = parts.hostname
        parts.port  # noqa: B018  (raises ValueError for a port out of range)
        if host:
            host.encode("idna")
    except (ValueError, UnicodeError):
        raise ValueError("That is not a web address.") from None
    if parts.scheme.lower() not in ("http", "https"):
        raise ValueError("Only http and https addresses can be opened.")
    if not host:
        raise ValueError("That web address has no site.")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("A web address cannot include a sign-in.")
    return value


def _string(value, limit, name, *, empty=False):
    if not isinstance(value, str) or len(value) > limit or (not empty and not value):
        raise ValueError(f"A step's {name} is up to {limit} characters.")
    return value


def check(action, args):
    """The validated arguments for ``action``, or ValueError; credentials raise Denied."""
    if action not in ACTIONS:
        raise ValueError("That is not a browser action.")
    args = {} if args is None else args
    if not isinstance(args, dict) or set(args) != ARGS[action]:
        raise ValueError(
            f"The {action} action takes: {', '.join(sorted(ARGS[action])) or 'nothing'}."
        )
    checked = {}
    for key, value in args.items():
        if key == "url":
            checked[key] = _url(value)
        elif key == "ref":
            checked[key] = _string(value, REF_LIMIT, "element")
        elif key == "text":
            limit = KEY_LIMIT if action == "press" else TEXT_LIMIT
            checked[key] = _string(value, limit, "text", empty=action == "type")
        elif key == "direction":
            if value not in ("up", "down"):
                raise ValueError("Scroll up or down.")
            checked[key] = value
        elif key == "seconds":
            if type(value) is not int or not 1 <= value <= 10:
                raise ValueError("Wait 1 to 10 seconds.")
            checked[key] = value
    if credential_rules(json.dumps(checked, ensure_ascii=False).encode()):
        raise Denied("A browser step cannot contain credentials.")
    return checked


def _cap(result):
    result = "" if result is None else str(result)
    if len(result) <= RESULT_LIMIT:
        return result
    return result[: RESULT_LIMIT - len(TRUNCATED)] + TRUNCATED


def _step(row):
    if row is None:
        return None
    step = dict(row)
    step["args"] = json.loads(step["args"])
    return step


class DeviceStore:
    def __init__(self, store, *, clock=time.time):
        self.store, self.clock = store, clock
        with store.tx() as db:
            if self.postgres:
                db.execute(text("SELECT pg_advisory_xact_lock(73114031)"))
            for statement in SCHEMA:
                db.execute(text(statement))
            columns = {column["name"] for column in inspect(db).get_columns("bud_devices")}
            if "workspace" not in columns:  # the workspace open in the app; NULL: any
                db.execute(text("ALTER TABLE bud_devices ADD COLUMN workspace TEXT"))

    @property
    def postgres(self):
        return self.store.engine.dialect.name == "postgresql"

    def now(self):
        return int(self.clock())

    def _get(self, db, step_id):
        row = (
            db.execute(
                text(f"SELECT {COLUMNS} FROM bud_device_steps WHERE id=:id"), {"id": step_id}
            )
            .mappings()
            .first()
        )
        if row is None:
            raise LookupError("That browser step no longer exists.")
        return _step(row)

    def get(self, step_id):
        with self.store.tx(write=False) as db:
            return self._get(db, step_id)

    def beat(self, user, device, workspace=None):
        """Record that this person's desktop app is open on ``device`` now, showing
        ``workspace`` (None: a device that claims steps from any workspace)."""
        device = device_id(device)
        with self.store.tx() as db:
            db.execute(
                text(
                    "INSERT INTO bud_devices (user_id, device_id, last_seen, workspace) "
                    "VALUES (:u, :d, :now, :w) "
                    "ON CONFLICT (user_id, device_id) DO UPDATE SET last_seen=:now, workspace=:w"
                ),
                {"u": user, "d": device, "now": self.now(), "w": workspace},
            )

    def online(self, user, workspace=None, within=ONLINE):
        """True when one of this person's devices sent a heartbeat in the last ``within`` s.

        With ``workspace``, only a device showing that workspace (or not saying which) counts:
        the app claims steps only for the workspace it has open."""
        scope = " AND (workspace IS NULL OR workspace=:w)" if workspace is not None else ""
        with self.store.tx(write=False) as db:
            row = db.execute(
                text(
                    f"SELECT 1 FROM bud_devices WHERE user_id=:u AND last_seen>=:since{scope} "
                    "LIMIT 1"
                ),
                {"u": user, "since": self.now() - within, "w": workspace},
            ).first()
        return row is not None

    def attach(self, tasks):
        """Expire a task's open steps in the same transaction that ends it (TaskStore hook)."""
        if self._end_in not in tasks.ended:
            tasks.ended.append(self._end_in)

    def _end_in(self, db, task_id):
        return db.execute(
            text(
                "UPDATE bud_device_steps SET state='expired', updated=:now "
                "WHERE task=:t AND state IN ('pending','claimed')"
            ),
            {"t": task_id, "now": self.now()},
        ).rowcount

    def end_task(self, task_id):
        """Expire the task's pending and claimed steps; returns how many."""
        with self.store.tx() as db:
            return self._end_in(db, task_id)

    def _assigner(self, db, task_id, workspace):
        """The person whose browser the task may use: its assigner, or for a delegated part
        its parent's assigner when the part carries the same one; None otherwise."""
        task = (
            db.execute(
                text("SELECT workspace, assigned_by, parent_id FROM bud_tasks WHERE id=:id"),
                {"id": task_id},
            )
            .mappings()
            .first()
        )
        if task is None:
            raise LookupError("That task no longer exists.")
        if task["workspace"] != workspace:
            return None
        if task["parent_id"] is not None:
            parent = db.execute(
                text("SELECT assigned_by FROM bud_tasks WHERE id=:id"), {"id": task["parent_id"]}
            ).scalar()
            if parent != task["assigned_by"]:
                return None
        return task["assigned_by"]

    def enqueue(self, task_id, workspace, user, action, args, key):
        """A pending step for ``user``'s desktop; the same (task, key) returns the step it made.

        ``user`` must be the person who assigned the task (Denied otherwise)."""
        if not isinstance(key, str) or not key or len(key) > 200:
            raise ValueError("A browser step needs a key.")
        checked = check(action, args)
        now = self.now()
        values = {
            "id": str(uuid4()),
            "task": task_id,
            "workspace": workspace,
            "user": user,
            "key": key,
            "action": action,
            "args": json.dumps(checked, sort_keys=True, ensure_ascii=False),
            "now": now,
        }
        with self.store.tx() as db:
            if self._assigner(db, task_id, workspace) != user:
                raise Denied(NOT_ASSIGNER)
            # A concurrent insert with the same key waits, then does nothing, on both dialects.
            db.execute(
                text(
                    "INSERT INTO bud_device_steps (id, task, workspace, user_id, seq, step_key, "
                    "action, args, state, created, updated) SELECT :id, :task, :workspace, :user, "
                    "COALESCE((SELECT MAX(seq) FROM bud_device_steps WHERE task=:task), 0) + 1, "
                    ":key, :action, :args, 'pending', :now, :now "
                    "ON CONFLICT (task, step_key) DO NOTHING"
                ),
                values,
            )
            step_id = db.execute(
                text("SELECT id FROM bud_device_steps WHERE task=:task AND step_key=:key"),
                values,
            ).scalar()
            return self._get(db, step_id)

    def _free(self, alias):
        """SQL for a step of :u that a device may take now, its task still open."""
        terminal = ", ".join(f"'{state}'" for state in TERMINAL)
        return (
            f"{alias}user_id=:u AND {alias}created>=:oldest AND ({alias}state='pending' OR "
            f"({alias}state='claimed' AND {alias}claimed_until<:now "
            f"AND {alias}action NOT IN {INTERACTIONS})) AND EXISTS (SELECT 1 FROM "
            f"bud_tasks t WHERE t.id={alias}task AND t.assigned_by={alias}user_id AND "
            f"t.state NOT IN ({terminal}))"
        )

    def open_workspaces(self, user, workspace=None):
        """The workspaces where ``user`` has steps a device could take now."""
        now = self.now()
        scope = "AND s.workspace=:workspace " if workspace is not None else ""
        with self.store.tx(write=False) as db:
            return db.scalars(
                text(
                    f"SELECT DISTINCT s.workspace FROM bud_device_steps s WHERE {self._free('s.')} "
                    f"{scope}ORDER BY s.workspace LIMIT :limit"
                ),
                {
                    "u": user,
                    "now": now,
                    "oldest": now - STEP_AGE + MIN_LEASE,
                    "limit": MAX_WORKSPACES,
                    "workspace": workspace,
                },
            ).all()

    def expire_for(self, user, workspace):
        """Expire ``user``'s open steps in ``workspace`` (they left it); returns how many."""
        with self.store.tx() as db:
            return db.execute(
                text(
                    "UPDATE bud_device_steps SET state='expired', updated=:now WHERE user_id=:u "
                    "AND workspace=:w AND state IN ('pending','claimed')"
                ),
                {"u": user, "w": workspace, "now": self.now()},
            ).rowcount

    def claim(self, user, device, lease=LEASE, *, workspaces=None, min_lease=MIN_LEASE):
        """The oldest open step of ``user`` for ``device``, leased for ``lease`` seconds, or None.

        Only pending steps or retryable steps with an expired lease qualify. Interactions
        may already have succeeded and cannot be replayed. Require at least ``min_lease``
        seconds before the 10-minute expiry. With ``workspaces``, only steps in those
        workspaces are considered. Another person's step is never claimed."""
        device = device_id(device)
        now = self.now()
        params = {"u": user, "now": now, "oldest": now - STEP_AGE + min_lease}
        scope = ""
        if workspaces is not None:
            if not workspaces:
                return None
            names = [f"w{index}" for index in range(len(workspaces))]
            scope = " AND s.workspace IN (" + ", ".join(":" + n for n in names) + ")"
            params.update(zip(names, workspaces, strict=True))
        candidates = (
            f"SELECT s.id, s.created FROM bud_device_steps s WHERE {self._free('s.')}{scope} "
            "ORDER BY s.created, s.seq, s.id"
        )
        grab = text(
            "UPDATE bud_device_steps SET state='claimed', claimed_by=:device, "
            f"claimed_until=:until, updated=:now WHERE id=:id AND {self._free('')}"
        )
        with self.store.tx() as db:
            suffix = " LIMIT 1 FOR UPDATE OF s SKIP LOCKED" if self.postgres else " LIMIT 20"
            for step_id, created in db.execute(text(candidates + suffix), params).all():
                until = min(now + lease, created + STEP_AGE)
                values = {**params, "id": step_id, "device": device, "until": until}
                if db.execute(grab, values).rowcount == 1:
                    return self._get(db, step_id)
        return None

    def finish(self, step_id, user, device, result, ok):
        """Record the claiming device's result, once, before its lease ends.

        A repeat from that device returns the stored step unchanged. Another person's step is a
        LookupError; a step this device does not hold (any longer) is Denied."""
        device = device_id(device)
        if not isinstance(ok, bool):
            raise ValueError("ok must be true or false.")
        values = {
            "id": step_id,
            "u": user,
            "device": device,
            "now": self.now(),
            "state": "done" if ok else "failed",
            "result": _cap(result),
        }
        with self.store.tx() as db:
            updated = db.execute(
                text(
                    "UPDATE bud_device_steps SET state=:state, result=:result, updated=:now "
                    "WHERE id=:id AND user_id=:u AND state='claimed' AND claimed_by=:device "
                    "AND claimed_until>=:now"
                ),
                values,
            ).rowcount
            step = self._get(db, step_id)
        if step["user_id"] != user:
            raise LookupError("That browser step no longer exists.")
        if updated == 1 or (step["state"] in ("done", "failed") and step["claimed_by"] == device):
            return step
        raise Denied(NOT_YOURS)

    def expire(self, now=None):
        """Fail uncertain interactions on lease loss and expire other steps after ten minutes."""
        now = self.now() if now is None else int(now)
        with self.store.tx() as db:
            uncertain = db.execute(
                text(
                    "UPDATE bud_device_steps SET state='failed', updated=:now, result=:reason "
                    f"WHERE state='claimed' AND claimed_until<:now AND action IN {INTERACTIONS}"
                ),
                {"now": now, "reason": UNCERTAIN},
            ).rowcount
            return (
                uncertain
                + db.execute(
                    text(
                        "UPDATE bud_device_steps SET state='expired', updated=:now "
                        "WHERE state IN ('pending','claimed') AND created<:oldest"
                    ),
                    {"now": now, "oldest": now - STEP_AGE},
                ).rowcount
            )

    def pending_for_task(self, task_id):
        """The task's steps still waiting for a device (pending or claimed), oldest first."""
        with self.store.tx(write=False) as db:
            rows = db.execute(
                text(
                    f"SELECT {COLUMNS} FROM bud_device_steps WHERE task=:t AND "
                    "state IN ('pending','claimed') ORDER BY seq"
                ),
                {"t": task_id},
            ).mappings()
            return [_step(row) for row in rows]
