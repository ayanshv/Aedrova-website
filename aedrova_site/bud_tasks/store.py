"""Durable Bud task state: tasks, worker leases, idempotent steps and approvals."""

import hashlib
import json
import time
from uuid import uuid4

from sqlalchemy import inspect, text

from aedrova_site.credential_patterns import credential_rules
from aedrova_site.store import Denied

STATES = (
    "assigned",
    "planning",
    "running",
    "awaiting_approval",
    "blocked",
    "completed",
    "failed",
    "cancelled",
)
TERMINAL = ("completed", "failed", "cancelled")
LEASABLE = ("assigned", "planning", "running")
# A question whose task ended in one of these was never answered, so it may be asked again.
REASKABLE = ("failed", "cancelled", "blocked")
MAX_ATTEMPTS = 5  # leases in a row that ended without reaching an approval or a planned retry
KEPT_STOPPING = "This task kept stopping unexpectedly."
TRANSITIONS = {
    "assigned": {"planning", "running", "blocked", "failed", "cancelled"},
    "planning": {"running", "blocked", "completed", "failed", "cancelled"},
    "running": {"planning", "awaiting_approval", "blocked", "completed", "failed", "cancelled"},
    "awaiting_approval": {"running", "failed", "cancelled"},
    "blocked": {"planning", "running", "failed", "cancelled"},
    "completed": set(),
    "failed": set(),
    "cancelled": set(),
}
ORIGINS = ("chat", "monitor", "handoff", "delegation")
STEP_STATES = ("started", "done", "failed")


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


def input_hash(value):
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(payload.encode()).hexdigest()


TASK_COLUMNS = (
    "id, workspace, dot, assigned_by, parent_id, title, request, state, plan, result, error, "
    "attempts, lease_owner, lease_until, created, updated, origin, billing_workspace, "
    "reply_to, retry_after"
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


def _task(row):
    if row is None:
        return None
    task = dict(row)
    for key in ("plan", "result"):
        if task[key] is not None:
            task[key] = json.loads(task[key])
    return task


def _step(row):
    if row is None:
        return None
    step = dict(row)
    step["input"] = json.loads(step["input"]) if step.get("input") else None
    return step


class TaskStore:
    def __init__(self, store, *, clock=time.time):
        self.store, self.clock = store, clock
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
            steps = {column["name"] for column in inspect(db).get_columns("bud_task_steps")}
            if "input" not in steps:
                db.execute(text("ALTER TABLE bud_task_steps ADD COLUMN input TEXT"))
            if "call_id" not in steps:
                db.execute(text("ALTER TABLE bud_task_steps ADD COLUMN call_id TEXT"))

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

    def _move(self, db, task, state, **fields):
        if state not in STATES:
            raise ValueError(f"Unknown task state: {state}")
        if state not in TRANSITIONS[task["state"]]:
            raise ValueError(f"A task cannot move from {task['state']} to {state}.")
        values = {"id": task["id"], "state": state, "updated": self.now(), **fields}
        assignments = ", ".join(f"{key}=:{key}" for key in values if key != "id")
        if state not in LEASABLE:
            assignments += ", lease_owner=NULL, lease_until=NULL"
        db.execute(text(f"UPDATE bud_tasks SET {assignments} WHERE id=:id"), values)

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
    ):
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
        with self.store.tx() as db:
            return self._insert(db, values)

    def _insert(self, db, values):
        db.execute(
            text(
                "INSERT INTO bud_tasks (id, workspace, dot, assigned_by, parent_id, title, "
                "request, origin, billing_workspace, reply_to, created, updated) VALUES "
                "(:id, :workspace, :dot, :assigned_by, :parent_id, :title, :request, "
                ":origin, :billing_workspace, :reply_to, :created, :updated)"
            ),
            values,
        )
        return self._get(db, values["id"])

    def create_for_question(
        self, workspace, dot, assigned_by, request, *, title, billing_workspace, reply_to
    ):
        """One chat task per question: returns (task, created).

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
        key = {"dot": dot, "user": assigned_by, "reply_to": reply_to}
        reaskable = ", ".join(f"'{state}'" for state in REASKABLE)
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
                        "assigned_by=:user AND reply_to=:reply_to AND state NOT IN "
                        f"({reaskable}) ORDER BY created DESC, id LIMIT 1"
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

    def listing(self, workspace, user, *, dot=None, limit=50, everyone=False):
        """The user's tasks in a workspace, or every task there when ``everyone`` (admins)."""
        query = f"SELECT {TASK_COLUMNS} FROM bud_tasks WHERE workspace=:w"
        params = {"w": workspace, "limit": max(1, min(int(limit), 200))}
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
        fields = {}
        if result is not None:
            fields["result"] = json.dumps(result)
        if error is not None:
            fields["error"] = str(error)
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

    def finish_step(self, step_id, state, *, external_ref=None, summary="", worker_id=None):
        if state not in ("done", "failed"):
            raise ValueError(f"A step can only finish as done or failed, not {state}.")
        with self.store.tx() as db:
            if worker_id is not None:
                step = self._step(db, step_id)
                if step is None:
                    raise LookupError("That step no longer exists.")
                self._fence(self._get(db, step["task"], lock=True), worker_id)
            changed = db.execute(
                text(
                    "UPDATE bud_task_steps SET state=:state, external_ref=:ref, "
                    "summary=:summary, updated=:now WHERE id=:id AND state='started'"
                ),
                {
                    "id": step_id,
                    "state": state,
                    "ref": external_ref,
                    "summary": summary,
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
        return dict(row)

    def request_approval(self, task_id, step_seq, preview, *, worker_id=None, approval_id=None):
        approval_id = approval_id or str(uuid4())
        with self.store.tx() as db:
            task = self._get(db, task_id, lock=True)
            self._fence(task, worker_id)
            self._move(db, task, "awaiting_approval", attempts=0)
            db.execute(
                text(
                    "INSERT INTO bud_approvals (id, task, step, preview, state, created) "
                    "VALUES (:id, :task, :step, :preview, 'pending', :now)"
                ),
                {
                    "id": approval_id,
                    "task": task_id,
                    "step": step_seq,
                    "preview": preview,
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
            return dict(row) if row else None

    def cancel(self, task_id, user, *, is_admin=False):
        with self.store.tx() as db:
            task = self._get(db, task_id, lock=True)
            if task["assigned_by"] != user and not is_admin:
                raise Denied("Only the person who assigned this task can cancel it.")
            self._move(db, task, "cancelled")
            db.execute(
                text(
                    "UPDATE bud_approvals SET state='cancelled', decided_by=:user, "
                    "decided=:now WHERE task=:task AND state='pending'"
                ),
                {"task": task_id, "user": user, "now": self.now()},
            )
