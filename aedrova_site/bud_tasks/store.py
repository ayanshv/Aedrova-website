"""Durable Bud task state: tasks, worker leases, idempotent steps and approvals."""

import hashlib
import json
import re
import time
from uuid import UUID, uuid4

from sqlalchemy import inspect, text

from aedrova_site.credential_patterns import credential_rules
from aedrova_site.store import Denied

STATES = (
    "assigned",
    "planning",
    "running",
    "awaiting_approval",
    "waiting_for_children",
    "waiting_for_app",
    "blocked",
    "completed",
    "failed",
    "cancelled",
)
TERMINAL = ("completed", "failed", "cancelled")
# Ended for delegation and topics: nothing moves a blocked task on by itself.
SETTLED = TERMINAL + ("blocked",)
LEASABLE = ("assigned", "planning", "running")
# A question whose task ended in one of these was never answered, so it may be asked again.
REASKABLE = ("failed", "cancelled", "blocked")
MAX_ATTEMPTS = 5  # leases in a row that ended without reaching an approval or a planned retry
KEPT_STOPPING = "This task kept stopping unexpectedly."
TRANSITIONS = {
    "assigned": {"planning", "running", "blocked", "failed", "cancelled"},
    "planning": {"running", "blocked", "completed", "failed", "cancelled"},
    "running": {
        "planning",
        "awaiting_approval",
        "waiting_for_children",
        "waiting_for_app",
        "blocked",
        "completed",
        "failed",
        "cancelled",
    },
    "awaiting_approval": {"running", "failed", "cancelled"},
    # Entered only by create_children; left for running only by wake_parents.
    "waiting_for_children": {"running", "cancelled"},
    # Entered when a task asks the person's desktop for a browser step; left for running only
    # by wake_device_tasks, once that step is finished or expired.
    "waiting_for_app": {"running", "cancelled"},
    "blocked": {"planning", "running", "failed", "cancelled"},
    "completed": set(),
    "failed": set(),
    "cancelled": set(),
}
ORIGINS = ("chat", "monitor", "handoff", "delegation", "channel")
STEP_STATES = ("started", "done", "failed")
FITS = ("best_fit", "capable", "not_suitable", "collaborative")
TOPIC_LIMIT = 80
MAX_PARTS = 4
HANDOFF_REQUEST_LIMIT = 4000
HANDOFF_CONTEXT_LIMIT = 2000


class LeaseLost(Exception):
    """The calling worker no longer holds the task lease; it must stop work on the task."""


SCHEMA = [
    """CREATE TABLE IF NOT EXISTS bud_tasks (
        id TEXT PRIMARY KEY, workspace TEXT NOT NULL, dot TEXT NOT NULL,
        assigned_by TEXT NOT NULL, parent_id TEXT, title TEXT NOT NULL, request TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'assigned', plan TEXT, result TEXT, error TEXT,
        attempts INTEGER NOT NULL DEFAULT 0, lease_owner TEXT, lease_until BIGINT,
        created BIGINT NOT NULL, updated BIGINT NOT NULL, origin TEXT NOT NULL DEFAULT 'chat',
        billing_workspace TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS bud_task_steps (
        id TEXT PRIMARY KEY, task TEXT NOT NULL, seq INTEGER NOT NULL, tool TEXT NOT NULL,
        input_hash TEXT NOT NULL, idempotency_key TEXT NOT NULL UNIQUE,
        state TEXT NOT NULL DEFAULT 'started', external_ref TEXT,
        summary TEXT NOT NULL DEFAULT '', created BIGINT NOT NULL, updated BIGINT NOT NULL,
        UNIQUE(task, seq))""",
    """CREATE TABLE IF NOT EXISTS bud_approvals (
        id TEXT PRIMARY KEY, task TEXT NOT NULL, step INTEGER NOT NULL, preview TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending', decided_by TEXT,
        created BIGINT NOT NULL, decided BIGINT)""",
    "CREATE INDEX IF NOT EXISTS bud_tasks_assigner ON bud_tasks(workspace,assigned_by,created)",
    "CREATE INDEX IF NOT EXISTS bud_tasks_lease ON bud_tasks(state,lease_until)",
    "CREATE INDEX IF NOT EXISTS bud_approvals_task ON bud_approvals(task,state)",
]
# Run after the columns they index exist.
INDEXES = [
    "CREATE INDEX IF NOT EXISTS bud_tasks_parent ON bud_tasks(parent_id)",
    # Replaced by bud_tasks_open_topic2, whose predicate also releases blocked tasks' topics.
    "DROP INDEX IF EXISTS bud_tasks_open_topic",
    # One open task per topic in a workspace; a task that ended or is blocked releases it.
    "CREATE UNIQUE INDEX IF NOT EXISTS bud_tasks_open_topic2 ON bud_tasks(workspace,topic) "
    "WHERE topic IS NOT NULL AND state NOT IN ('completed','failed','cancelled','blocked')",
    # One task per monitor run: "<monitor id>:<local date>".
    "CREATE UNIQUE INDEX IF NOT EXISTS bud_tasks_run_key ON bud_tasks(run_key) "
    "WHERE run_key IS NOT NULL",
]


def input_hash(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


TASK_COLUMNS = (
    "id, workspace, dot, assigned_by, parent_id, title, request, state, plan, result, error, "
    "attempts, lease_owner, lease_until, created, updated, origin, billing_workspace, "
    "reply_to, retry_after, fit, topic, handoff, children_ended, run_key, channel, thread, avatar"
)  # never the conversation, which only conversation() reads
OPAQUE = "encrypted_content"


def _checkable(value):
    """The value without provider-encrypted reasoning blobs.

    ``encrypted_content`` is opaque base64 the model provider encrypted for itself; it holds
    nothing readable and can match credential patterns by chance, so it is not checked."""
    if isinstance(value, dict):
        return {k: _checkable(v) for k, v in value.items() if k != OPAQUE}
    if isinstance(value, list):
        return [_checkable(v) for v in value]
    return value


def _json(value):
    """JSON text for a stored value; credentials are refused, never stored."""
    encoded = json.dumps(value, sort_keys=True, default=str, ensure_ascii=False)
    checked = json.dumps(_checkable(value), sort_keys=True, default=str, ensure_ascii=False)
    if credential_rules(checked.encode()):
        raise Denied("Task data cannot contain credentials.")
    return encoded


def normalise_topic(topic):
    """Lowercase words joined by "-", at most 80 characters; "" when no words are left."""
    words = re.findall(r"[^\W_]+", str(topic or "").lower())
    return "-".join(words)[:TOPIC_LIMIT].strip("-")


def _handoff(handoff):
    """The validated hand-off with ``context`` defaulted, or ValueError."""
    if not isinstance(handoff, dict):
        raise ValueError("A hand-off must be an object.")
    if set(handoff) - {"target", "request", "context"}:
        raise ValueError("A hand-off has only a target, a request and context.")
    target, request = handoff.get("target"), handoff.get("request")
    context = handoff.get("context", "")
    if not isinstance(target, str):
        raise ValueError("A hand-off needs a target.")
    if target != "main":
        try:
            target = str(UUID(target))
        except ValueError:
            raise ValueError("A hand-off goes to the main agent or a Bud.") from None
    if not isinstance(request, str) or not request.strip():
        raise ValueError("A hand-off needs a request.")
    if len(request) > HANDOFF_REQUEST_LIMIT:
        raise ValueError("A hand-off request is too long.")
    if not isinstance(context, str) or len(context) > HANDOFF_CONTEXT_LIMIT:
        raise ValueError("A hand-off's context is too long.")
    return {"target": target, "request": request, "context": context}


def _task(row):
    if row is None:
        return None
    task = dict(row)
    for key in ("plan", "result", "handoff", "avatar"):
        if task.get(key) is not None:
            task[key] = json.loads(task[key])
    return task


def _step(row):
    if row is None:
        return None
    step = dict(row)
    step["input"] = json.loads(step["input"]) if step.get("input") else None
    step["card"] = json.loads(step["card"]) if step.get("card") else None
    return step


def _approval_row(row):
    approval = dict(row)
    approval["card"] = json.loads(approval["card"]) if approval.get("card") else None
    return approval


class TaskStore:
    def __init__(self, store, *, clock=time.time):
        self.store, self.clock = store, clock
        # Called as hook(db, task_id) inside the transaction that ends a task (see _move).
        self.ended = []
        # Called as hook(db, task, state) as a task moves to ``state``; ``task`` is its row
        # from before the move. A failing hook must never undo the move (see channel.publisher).
        self.moved = []
        with store.tx() as db:
            if self.postgres:
                db.execute(text("SELECT pg_advisory_xact_lock(73114011)"))
            for statement in SCHEMA:
                db.execute(text(statement))
            columns = {column["name"] for column in inspect(db).get_columns("bud_tasks")}
            if "reply_to" not in columns:
                db.execute(text("ALTER TABLE bud_tasks ADD COLUMN reply_to TEXT"))
            if "conversation" not in columns:
                db.execute(text("ALTER TABLE bud_tasks ADD COLUMN conversation TEXT"))
            if "retry_after" not in columns:
                db.execute(text("ALTER TABLE bud_tasks ADD COLUMN retry_after BIGINT"))
            for name, kind in (
                ("fit", "TEXT"),
                ("topic", "TEXT"),
                ("handoff", "TEXT"),
                ("children_ended", "INTEGER"),
                ("part", "INTEGER"),  # a delegated part's place in its parent's split
                ("run_key", "TEXT"),  # a monitor run's "<monitor id>:<local date>"
                ("channel", "TEXT"),  # the channel a channel task was asked in
                ("thread", "TEXT"),  # the thread root, when it was asked in a thread
                ("avatar", "TEXT"),  # the Bud's avatar, for the answer posted in the channel
                ("background", "TEXT"),  # recent messages around the mention, never listed
            ):
                if name not in columns:
                    db.execute(text(f"ALTER TABLE bud_tasks ADD COLUMN {name} {kind}"))
            for statement in INDEXES:
                db.execute(text(statement))
            steps = {column["name"] for column in inspect(db).get_columns("bud_task_steps")}
            if "input" not in steps:
                db.execute(text("ALTER TABLE bud_task_steps ADD COLUMN input TEXT"))
            if "call_id" not in steps:
                db.execute(text("ALTER TABLE bud_task_steps ADD COLUMN call_id TEXT"))
            if "card" not in steps:  # a file card the desktop shows with the step
                db.execute(text("ALTER TABLE bud_task_steps ADD COLUMN card TEXT"))
            approvals = {column["name"] for column in inspect(db).get_columns("bud_approvals")}
            for name in ("card", "guard"):  # the card shown and the guard the yes runs with
                if name not in approvals:
                    db.execute(text(f"ALTER TABLE bud_approvals ADD COLUMN {name} TEXT"))

    @property
    def postgres(self):
        return self.store.engine.dialect.name == "postgresql"

    def now(self):
        return int(self.clock())

    def _get(self, db, task_id, *, lock=False):
        suffix = " FOR UPDATE" if lock and self.postgres else ""
        row = (
            db.execute(
                text(f"SELECT {TASK_COLUMNS} FROM bud_tasks WHERE id=:id" + suffix),
                {"id": task_id},
            )
            .mappings()
            .first()
        )
        if row is None:
            raise LookupError("That task no longer exists.")
        return _task(row)

    def _fence(self, task, worker_id):
        if worker_id is None:
            return
        if task["lease_owner"] != worker_id or (task["lease_until"] or 0) < self.now():
            raise LeaseLost("This worker no longer holds the task lease.")

    def _move(self, db, task, state, *, wake=False, **fields):
        if state not in STATES:
            raise ValueError(f"Unknown task state: {state}")
        if state not in TRANSITIONS[task["state"]]:
            raise ValueError(f"A task cannot move from {task['state']} to {state}.")
        if task["state"] == "waiting_for_children" and state == "running" and not wake:
            raise ValueError("A task waiting for its parts resumes only when they all end.")
        if task["state"] == "waiting_for_app" and state == "running" and not wake:
            raise ValueError("A task waiting for the desktop resumes only when its step ends.")
        values = {"id": task["id"], "state": state, "updated": self.now(), **fields}
        assignments = ", ".join(f"{key}=:{key}" for key in values if key != "id")
        if state not in LEASABLE:
            assignments += ", lease_owner=NULL, lease_until=NULL"
        db.execute(text(f"UPDATE bud_tasks SET {assignments} WHERE id=:id"), values)
        for hook in self.moved:
            hook(db, task, state)
        if state in TERMINAL:
            for hook in self.ended:
                hook(db, task["id"])

    def create(
        self,
        workspace,
        dot,
        assigned_by,
        request,
        *,
        title,
        origin="chat",
        parent_id=None,
        billing_workspace,
        reply_to=None,
        run_key=None,
    ):
        """A new task. With ``run_key``, at most one task exists per key: a repeat returns
        the task already made for it, unchanged."""
        if origin not in ORIGINS:
            raise ValueError(f"Unknown task origin: {origin}")
        now = self.now()
        values = dict(
            id=str(uuid4()),
            workspace=workspace,
            dot=dot,
            assigned_by=assigned_by,
            parent_id=parent_id,
            title=title,
            request=request,
            origin=origin,
            billing_workspace=billing_workspace,
            reply_to=reply_to,
            created=now,
            updated=now,
        )
        if run_key is not None and (not isinstance(run_key, str) or not run_key):
            raise ValueError("A run key must be text.")
        with self.store.tx() as db:
            if run_key is None:
                return self._insert(db, values)
            # A concurrent insert with the same key waits, then does nothing, on both dialects.
            self._insert(
                db,
                {**values, "run_key": run_key},
                conflict=" ON CONFLICT (run_key) WHERE run_key IS NOT NULL DO NOTHING",
            )
            row = (
                db.execute(
                    text(f"SELECT {TASK_COLUMNS} FROM bud_tasks WHERE run_key=:key"),
                    {"key": run_key},
                )
                .mappings()
                .first()
            )
            return _task(row)

    def by_run_key(self, run_key):
        """The task made for a monitor run key, or None."""
        with self.store.tx(write=False) as db:
            row = (
                db.execute(
                    text(f"SELECT {TASK_COLUMNS} FROM bud_tasks WHERE run_key=:key"),
                    {"key": run_key},
                )
                .mappings()
                .first()
            )
        return _task(row) if row is not None else None

    def _insert(self, db, values, *, conflict=""):
        db.execute(
            text(
                "INSERT INTO bud_tasks (id, workspace, dot, assigned_by, parent_id, title, "
                "request, origin, billing_workspace, reply_to, created, updated, part, "
                "run_key, channel, thread, avatar, background) VALUES (:id, :workspace, :dot, "
                ":assigned_by, :parent_id, :title, :request, :origin, :billing_workspace, "
                ":reply_to, :created, :updated, :part, :run_key, :channel, :thread, :avatar, "
                ":background)" + conflict
            ),
            {
                "part": None,
                "run_key": None,
                "channel": None,
                "thread": None,
                "avatar": None,
                "background": None,
                **values,
            },
        )
        if conflict:
            return None
        return self._get(db, values["id"])

    def create_for_question(
        self,
        workspace,
        dot,
        assigned_by,
        request,
        *,
        title,
        billing_workspace,
        reply_to,
        retry_failed=True,
        channel=None,
    ):
        """One chat task per question: returns (task, created).

        ``channel`` makes it a channel task: ``{"channel", "thread", "avatar", "background"}``,
        where the question is the mention's message id.

        While a task for this (dot, assigner, question) is still open, or completed
        (the question is answered), that task is returned instead of a second one, so a retried
        request never repeats writes or posts a second reply. Only a task that ended failed,
        cancelled or blocked lets the question be asked again as a new task."""
        now = self.now()
        values = dict(
            id=str(uuid4()),
            workspace=workspace,
            dot=dot,
            assigned_by=assigned_by,
            parent_id=None,
            title=title,
            request=request,
            origin="chat",
            billing_workspace=billing_workspace,
            reply_to=reply_to,
            created=now,
            updated=now,
        )
        if channel is not None:
            values.update(
                origin="channel",
                channel=channel["channel"],
                thread=channel.get("thread"),
                avatar=_json(channel.get("avatar") or {}),
                background=_json(channel.get("background") or []),
            )
        key = {"dot": dot, "user": assigned_by, "reply_to": reply_to}
        eligible = ""
        if retry_failed:
            reaskable = ", ".join(f"'{state}'" for state in REASKABLE)
            eligible = f" AND state NOT IN ({reaskable})"
        with self.store.tx() as db:
            if self.postgres:
                db.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 73114013))"),
                    {"k": f"bud-task-question:{dot}:{assigned_by}:{reply_to}"},
                )
            row = (
                db.execute(
                    text(
                        f"SELECT {TASK_COLUMNS} FROM bud_tasks WHERE dot=:dot AND "
                        f"assigned_by=:user AND reply_to=:reply_to{eligible} "
                        "ORDER BY created DESC, id LIMIT 1"
                    ),
                    key,
                )
                .mappings()
                .first()
            )
            if row is not None:  # at most one: a new task is only made when none is left
                return _task(row), False
            return self._insert(db, values), True

    def get(self, task_id):
        with self.store.tx(write=False) as db:
            return self._get(db, task_id)

    def background(self, task_id):
        """The recent messages saved with a channel task, oldest first; [] for any other."""
        with self.store.tx(write=False) as db:
            raw = db.scalar(text("SELECT background FROM bud_tasks WHERE id=:id"), {"id": task_id})
        return json.loads(raw) if raw else []

    def listing(self, workspace, user, *, dot=None, limit=50, everyone=False, top_level=False):
        """The user's tasks in a workspace, or every task there when ``everyone`` (admins).

        ``top_level`` leaves out delegated parts (tasks with a parent)."""
        query = f"SELECT {TASK_COLUMNS} FROM bud_tasks WHERE workspace=:w"
        params = {"w": workspace, "limit": max(1, min(int(limit), 200))}
        if top_level:
            query += " AND parent_id IS NULL"
        if not everyone:
            query += " AND assigned_by=:u"
            params["u"] = user
        if dot is not None:
            query += " AND dot=:dot"
            params["dot"] = dot
        query += " ORDER BY created DESC, id LIMIT :limit"
        with self.store.tx(write=False) as db:
            return [_task(row) for row in db.execute(text(query), params).mappings()]

    def lease(self, worker_id, seconds=120):
        now = self.now()
        states = ", ".join(f"'{state}'" for state in LEASABLE)
        free = (
            f"state IN ({states}) AND (lease_until IS NULL OR lease_until<:now) "
            "AND (retry_after IS NULL OR retry_after<=:now)"
        )
        exhausted = f"SELECT id FROM bud_tasks WHERE {free} AND attempts>=:max ORDER BY id"
        candidates = f"SELECT id FROM bud_tasks WHERE {free} AND attempts<:max ORDER BY created, id"
        claim = text(
            "UPDATE bud_tasks SET lease_owner=:worker, lease_until=:until, "
            f"attempts=attempts+1, updated=:now WHERE id=:id AND {free} AND attempts<:max"
        )
        params = {"worker": worker_id, "until": now + seconds, "now": now, "max": MAX_ATTEMPTS}
        with self.store.tx() as db:
            self._fail_exhausted(db, exhausted, now)
            if self.postgres:
                ids = db.scalars(
                    text(candidates + " LIMIT 1 FOR UPDATE SKIP LOCKED"),
                    {"now": now, "max": MAX_ATTEMPTS},
                ).all()
            else:
                ids = db.scalars(
                    text(candidates + " LIMIT 20"), {"now": now, "max": MAX_ATTEMPTS}
                ).all()
            for task_id in ids:
                if db.execute(claim, {**params, "id": task_id}).rowcount == 1:
                    return self._get(db, task_id)
        return None

    def _fail_exhausted(self, db, query, now):
        """Fail unleased tasks whose earlier leases all ended without progress, e.g. crashes."""
        suffix = " LIMIT 20 FOR UPDATE SKIP LOCKED" if self.postgres else " LIMIT 20"
        for task_id in db.scalars(text(query + suffix), {"now": now, "max": MAX_ATTEMPTS}).all():
            task = self._get(db, task_id, lock=True)
            if (
                task["state"] in LEASABLE
                and (task["lease_until"] is None or task["lease_until"] < now)
                and task["attempts"] >= MAX_ATTEMPTS
            ):
                self._move(db, task, "failed", error=KEPT_STOPPING)

    def renew(self, task_id, worker_id, seconds=120):
        now = self.now()
        with self.store.tx() as db:
            changed = db.execute(
                text(
                    "UPDATE bud_tasks SET lease_until=:until, updated=:now "
                    "WHERE id=:id AND lease_owner=:worker AND lease_until IS NOT NULL"
                ),
                {"id": task_id, "worker": worker_id, "until": now + seconds, "now": now},
            ).rowcount
        if changed != 1:
            raise LeaseLost("This worker no longer holds the task lease.")

    def release(self, task_id, worker_id):
        with self.store.tx() as db:
            db.execute(
                text(
                    "UPDATE bud_tasks SET lease_owner=NULL, lease_until=NULL, updated=:now "
                    "WHERE id=:id AND lease_owner=:worker"
                ),
                {"id": task_id, "worker": worker_id, "now": self.now()},
            )

    def transition(self, task_id, state, *, result=None, error=None, worker_id=None):
        if state == "waiting_for_children":
            raise ValueError("A task waits for its parts only by creating them.")
        fields = {}
        if result is not None:
            fields["result"] = json.dumps(result)
        if error is not None:
            fields["error"] = str(error)
        if state == "waiting_for_app":
            fields["attempts"] = 0  # waiting is progress, like an approval
        with self.store.tx() as db:
            task = self._get(db, task_id, lock=True)
            self._fence(task, worker_id)
            self._move(db, task, state, **fields)

    def start_step(self, task_id, tool, input, *, worker_id=None, call_id=None):
        """Open a step before its tool runs. The validated input is kept for resume checks."""
        now = self.now()
        stored = _json(input)
        with self.store.tx() as db:
            task = self._get(db, task_id, lock=True)
            self._fence(task, worker_id)
            if task["state"] not in LEASABLE:
                raise ValueError(f"A {task['state']} task cannot start a step.")
            seq = (
                db.scalar(
                    text("SELECT MAX(seq) FROM bud_task_steps WHERE task=:task"),
                    {"task": task_id},
                )
                or 0
            ) + 1
            step_id = str(uuid4())
            db.execute(
                text(
                    "INSERT INTO bud_task_steps (id, task, seq, tool, input_hash, "
                    "idempotency_key, state, input, call_id, created, updated) VALUES (:id, "
                    ":task, :seq, :tool, :hash, :key, 'started', :input, :call_id, :now, :now)"
                ),
                {
                    "id": step_id,
                    "task": task_id,
                    "seq": seq,
                    "tool": tool,
                    "hash": input_hash(input),
                    "key": f"{task_id}:{seq}",
                    "input": stored,
                    "call_id": call_id,
                    "now": now,
                },
            )
            return self._step(db, step_id)

    def _step(self, db, step_id):
        row = (
            db.execute(text("SELECT * FROM bud_task_steps WHERE id=:id"), {"id": step_id})
            .mappings()
            .first()
        )
        return _step(row)

    def finish_step(
        self, step_id, state, *, external_ref=None, summary="", worker_id=None, card=None
    ):
        if state not in ("done", "failed"):
            raise ValueError(f"A step can only finish as done or failed, not {state}.")
        stored = None if card is None else _json(card)
        with self.store.tx() as db:
            if worker_id is not None:
                step = self._step(db, step_id)
                if step is None:
                    raise LookupError("That step no longer exists.")
                self._fence(self._get(db, step["task"], lock=True), worker_id)
            changed = db.execute(
                text(
                    "UPDATE bud_task_steps SET state=:state, external_ref=:ref, "
                    "summary=:summary, card=:card, updated=:now "
                    "WHERE id=:id AND state='started'"
                ),
                {
                    "id": step_id,
                    "state": state,
                    "ref": external_ref,
                    "summary": summary,
                    "card": stored,
                    "now": self.now(),
                },
            ).rowcount
        if changed != 1:
            raise ValueError("That step is not open.")

    def steps(self, task_id):
        with self.store.tx(write=False) as db:
            rows = db.execute(
                text("SELECT * FROM bud_task_steps WHERE task=:task ORDER BY seq"),
                {"task": task_id},
            ).mappings()
            return [_step(row) for row in rows]

    def open_step(self, task_id):
        with self.store.tx(write=False) as db:
            row = (
                db.execute(
                    text(
                        "SELECT * FROM bud_task_steps WHERE task=:task AND state='started' "
                        "ORDER BY seq DESC LIMIT 1"
                    ),
                    {"task": task_id},
                )
                .mappings()
                .first()
            )
            return _step(row)

    def step_for_call(self, task_id, call_id):
        """The step opened for a model function call, if that call already ran."""
        with self.store.tx(write=False) as db:
            row = (
                db.execute(
                    text(
                        "SELECT * FROM bud_task_steps WHERE task=:task AND call_id=:call "
                        "ORDER BY seq DESC LIMIT 1"
                    ),
                    {"task": task_id, "call": call_id},
                )
                .mappings()
                .first()
            )
            return _step(row)

    def conversation(self, task_id):
        """The worker's saved model conversation for this task, or None."""
        with self.store.tx(write=False) as db:
            value = db.scalar(
                text("SELECT conversation FROM bud_tasks WHERE id=:id"), {"id": task_id}
            )
        return json.loads(value) if value else None

    def save_conversation(self, task_id, conversation, *, worker_id=None):
        stored = _json(conversation)
        with self.store.tx() as db:
            task = self._get(db, task_id, lock=True)
            self._fence(task, worker_id)
            db.execute(
                text("UPDATE bud_tasks SET conversation=:c, updated=:now WHERE id=:id"),
                {"id": task_id, "c": stored, "now": self.now()},
            )

    def defer(self, task_id, until, *, worker_id=None):
        """Release the task without changing its state; no worker leases it before ``until``."""
        with self.store.tx() as db:
            task = self._get(db, task_id, lock=True)
            self._fence(task, worker_id)
            db.execute(
                text(
                    "UPDATE bud_tasks SET retry_after=:until, lease_owner=NULL, "
                    "lease_until=NULL, attempts=0, updated=:now WHERE id=:id"
                ),
                {"id": task_id, "until": int(until), "now": self.now()},
            )

    def approval(self, approval_id):
        with self.store.tx(write=False) as db:
            try:
                return self._approval(db, approval_id)
            except LookupError:
                return None

    def _approval(self, db, approval_id, *, lock=False):
        suffix = " FOR UPDATE" if lock and self.postgres else ""
        row = (
            db.execute(
                text("SELECT * FROM bud_approvals WHERE id=:id" + suffix), {"id": approval_id}
            )
            .mappings()
            .first()
        )
        if row is None:
            raise LookupError("That approval no longer exists.")
        return _approval_row(row)

    def request_approval(
        self, task_id, step_seq, preview, *, worker_id=None, approval_id=None, card=None, guard=None
    ):
        """Ask for a decision. ``preview`` is the text every desktop shows; ``card`` (JSON,
        credentials refused) is the richer view newer desktops show, and ``guard`` is what the
        approved call runs with."""
        approval_id = approval_id or str(uuid4())
        stored = None if card is None else _json(card)
        with self.store.tx() as db:
            task = self._get(db, task_id, lock=True)
            self._fence(task, worker_id)
            self._move(db, task, "awaiting_approval", attempts=0)
            db.execute(
                text(
                    "INSERT INTO bud_approvals (id, task, step, preview, state, created, card, "
                    "guard) VALUES (:id, :task, :step, :preview, 'pending', :now, :card, :guard)"
                ),
                {
                    "id": approval_id,
                    "task": task_id,
                    "step": step_seq,
                    "preview": preview,
                    "card": stored,
                    "guard": guard,
                    "now": self.now(),
                },
            )
            return self._approval(db, approval_id)

    def decide(self, approval_id, user, approve: bool):
        with self.store.tx() as db:
            # Lock order is task, then approval, the same as cancel, so they cannot deadlock.
            task = self._get(db, self._approval(db, approval_id)["task"], lock=True)
            approval = self._approval(db, approval_id, lock=True)
            if approval["state"] != "pending":
                raise ValueError("This approval was already decided.")
            db.execute(
                text(
                    "UPDATE bud_approvals SET state=:state, decided_by=:user, decided=:now "
                    "WHERE id=:id"
                ),
                {
                    "id": approval_id,
                    "state": "approved" if approve else "rejected",
                    "user": user,
                    "now": self.now(),
                },
            )
            self._move(db, task, "running")

    def pending_approval(self, task_id):
        with self.store.tx(write=False) as db:
            row = (
                db.execute(
                    text(
                        "SELECT * FROM bud_approvals WHERE task=:task AND state='pending' "
                        "ORDER BY created DESC, id LIMIT 1"
                    ),
                    {"task": task_id},
                )
                .mappings()
                .first()
            )
            return _approval_row(row) if row else None

    def cancel(self, task_id, user, *, is_admin=False):
        """Cancel the task and its unfinished delegated parts, with their pending approvals."""
        with self.store.tx() as db:
            # Lock order is the parent, then its children by id, so cancels cannot deadlock.
            task = self._get(db, task_id, lock=True)
            if task["assigned_by"] != user and not is_admin:
                raise Denied("Only the person who assigned this task can cancel it.")
            self._cancel(db, task, user)

    def _cancel(self, db, task, user):
        terminal = ", ".join(f"'{state}'" for state in TERMINAL)
        suffix = " FOR UPDATE" if self.postgres else ""
        self._move(db, task, "cancelled")
        children = db.scalars(
            text(
                "SELECT id FROM bud_tasks WHERE parent_id=:parent AND state NOT IN "
                f"({terminal}) ORDER BY id" + suffix
            ),
            {"parent": task["id"]},
        ).all()
        for child_id in children:
            self._move(db, self._get(db, child_id), "cancelled")
        for cancelled in (task["id"], *children):
            db.execute(
                text(
                    "UPDATE bud_approvals SET state='cancelled', decided_by=:user, "
                    "decided=:now WHERE task=:task AND state='pending'"
                ),
                {"task": cancelled, "user": user, "now": self.now()},
            )

    def cancel_monitor_tasks(self, monitor_id):
        """Cancel a deleted monitor's unfinished tasks and their parts; returns how many."""
        terminal = ", ".join(f"'{state}'" for state in TERMINAL)
        prefix = f"{monitor_id}:"
        suffix = " FOR UPDATE" if self.postgres else ""
        with self.store.tx() as db:
            found = db.scalars(
                text(
                    "SELECT id FROM bud_tasks WHERE origin='monitor' AND run_key IS NOT NULL "
                    "AND substr(run_key, 1, :n)=:prefix AND state NOT IN "
                    f"({terminal}) ORDER BY id" + suffix
                ),
                {"n": len(prefix), "prefix": prefix},
            ).all()
            for task_id in found:
                self._cancel(db, self._get(db, task_id), None)
            return len(found)

    def set_fit(self, task_id, fit, *, worker_id):
        if fit is not None and fit not in FITS:
            raise ValueError(f"Unknown fit: {fit}")
        self._set(task_id, worker_id, fit=fit)

    def set_handoff(self, task_id, handoff, *, worker_id):
        stored = None if handoff is None else _json(_handoff(handoff))
        self._set(task_id, worker_id, handoff=stored)

    def _set(self, task_id, worker_id, **fields):
        with self.store.tx() as db:
            task = self._get(db, task_id, lock=True)
            self._fence(task, worker_id)
            assignments = ", ".join(f"{key}=:{key}" for key in fields)
            db.execute(
                text(f"UPDATE bud_tasks SET {assignments}, updated=:now WHERE id=:id"),
                {**fields, "id": task_id, "now": self.now()},
            )

    def claim_topic(self, task_id, topic, *, worker_id):
        """Claim a topic for this task in its workspace.

        Returns the other open task that already holds the topic, without claiming it, or None
        once claimed (or when the topic is empty). One open task per topic and workspace."""
        topic = normalise_topic(topic)
        if not topic:
            return None
        settled = ", ".join(f"'{state}'" for state in SETTLED)
        with self.store.tx() as db:
            task = self._get(db, task_id, lock=True)
            self._fence(task, worker_id)
            if task["topic"] == topic:
                return None
            if self.postgres:  # serialises claims; the unique index is the backstop
                db.execute(
                    text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 73114017))"),
                    {"k": f"bud-task-topic:{task['workspace']}:{topic}"},
                )
            row = (
                db.execute(
                    text(
                        f"SELECT {TASK_COLUMNS} FROM bud_tasks WHERE workspace=:w AND "
                        f"topic=:topic AND id<>:id AND state NOT IN ({settled}) "
                        "ORDER BY created, id LIMIT 1"
                    ),
                    {"w": task["workspace"], "topic": topic, "id": task_id},
                )
                .mappings()
                .first()
            )
            if row is not None:
                return _task(row)
            db.execute(
                text("UPDATE bud_tasks SET topic=:topic, updated=:now WHERE id=:id"),
                {"topic": topic, "id": task_id, "now": self.now()},
            )
            return None

    def create_children(self, parent_id, parts, *, worker_id):
        """Delegate 1 to 4 parts as child tasks; the parent waits until they all end.

        The parent must be running under this worker's lease. Children cannot delegate."""
        if not isinstance(parts, list) or not 1 <= len(parts) <= MAX_PARTS:
            raise ValueError(f"A task can be split into 1 to {MAX_PARTS} parts.")
        for part in parts:
            if not isinstance(part, dict) or not all(
                isinstance(part.get(key), str) and part[key].strip()
                for key in ("dot", "request", "title")
            ):
                raise ValueError("Each part needs a Bud, a request and a title.")
        if worker_id is None:
            raise LeaseLost("Only the worker holding the task lease can split it.")
        now = self.now()
        with self.store.tx() as db:
            parent = self._get(db, parent_id, lock=True)
            self._fence(parent, worker_id)
            if parent["origin"] == "delegation" or parent["parent_id"] is not None:
                raise ValueError("A delegated part cannot be split again.")
            self._move(db, parent, "waiting_for_children", attempts=0, children_ended=0)
            return [
                self._insert(
                    db,
                    dict(
                        id=str(uuid4()),
                        workspace=parent["workspace"],
                        dot=part["dot"],
                        assigned_by=parent["assigned_by"],
                        parent_id=parent_id,
                        title=part["title"],
                        request=part["request"],
                        origin="delegation",
                        billing_workspace=parent["billing_workspace"],
                        reply_to=None,
                        created=now,
                        updated=now,
                        part=index,
                        # A part works in the conversation its parent was asked in.
                        channel=parent["channel"],
                        thread=parent["thread"],
                    ),
                )
                for index, part in enumerate(parts)
            ]

    def children(self, parent_id):
        with self.store.tx(write=False) as db:
            rows = db.execute(
                text(
                    f"SELECT {TASK_COLUMNS} FROM bud_tasks WHERE parent_id=:parent "
                    "ORDER BY part, id"
                ),
                {"parent": parent_id},
            ).mappings()
            return [_task(row) for row in rows]

    def wake_parents(self):
        """Move each waiting parent whose parts have all ended back to running. Returns how many.

        A part has ended when it is terminal or blocked. ``children_ended`` records how many
        parts had ended when the parent woke; it is not a count of successes. Safe for
        concurrent workers: candidates are locked (SKIP LOCKED on Postgres) and re-checked
        under the lock, so a parent cancelled meanwhile is never woken."""
        with self.store.tx(write=False) as db:  # cheap check before taking a write lock
            if (
                db.scalar(
                    text("SELECT 1 FROM bud_tasks WHERE state='waiting_for_children' LIMIT 1")
                )
                is None
            ):
                return 0
        settled = ", ".join(f"'{state}'" for state in SETTLED)
        finished = (
            "SELECT id FROM bud_tasks p WHERE state='waiting_for_children' "
            "AND EXISTS (SELECT 1 FROM bud_tasks c WHERE c.parent_id=p.id) "
            "AND NOT EXISTS (SELECT 1 FROM bud_tasks c WHERE c.parent_id=p.id "
            f"AND c.state NOT IN ({settled})) ORDER BY id LIMIT 50"
        )
        if self.postgres:
            finished += " FOR UPDATE OF p SKIP LOCKED"
        counts = text(
            f"SELECT COUNT(*) AS total, SUM(CASE WHEN state IN ({settled}) THEN 1 ELSE 0 END) "
            "AS ended FROM bud_tasks WHERE parent_id=:parent"
        )
        woken = 0
        with self.store.tx() as db:
            for parent_id in db.scalars(text(finished)).all():
                parent = self._get(db, parent_id, lock=True)
                if parent["state"] != "waiting_for_children":
                    continue
                row = db.execute(counts, {"parent": parent_id}).mappings().first()
                if not row["total"] or row["ended"] != row["total"]:
                    continue
                self._move(db, parent, "running", wake=True, children_ended=row["total"])
                woken += 1
        return woken

    def wake_device_tasks(self, devices):
        """Move each task waiting for the desktop whose browser step is finished or expired
        back to running. Returns how many.

        ``devices`` is the DeviceStore; its steps older than their expiry are expired first. A
        task wakes once it has no pending or claimed step left. Candidates are locked (SKIP
        LOCKED on Postgres) and re-checked under the lock, so a task cancelled meanwhile is
        never woken."""
        with self.store.tx(write=False) as db:  # cheap check before taking a write lock
            if (
                db.scalar(text("SELECT 1 FROM bud_tasks WHERE state='waiting_for_app' LIMIT 1"))
                is None
            ):
                return 0
        devices.expire()
        open_step = (
            "SELECT 1 FROM bud_device_steps s WHERE s.task=t.id "
            "AND s.state IN ('pending','claimed')"
        )
        ready = (
            "SELECT id FROM bud_tasks t WHERE state='waiting_for_app' "
            f"AND NOT EXISTS ({open_step}) ORDER BY id LIMIT 50"
        )
        if self.postgres:
            ready += " FOR UPDATE OF t SKIP LOCKED"
        woken = 0
        with self.store.tx() as db:
            for task_id in db.scalars(text(ready)).all():
                task = self._get(db, task_id, lock=True)
                if task["state"] != "waiting_for_app":
                    continue
                self._move(db, task, "running", wake=True)
                woken += 1
        return woken
