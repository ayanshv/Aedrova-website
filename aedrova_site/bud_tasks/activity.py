"""Shared workspace activity log: the main agent and every Bud record work here and search it
before starting, so nobody repeats work. Visibility is enforced in every read."""

import json
import re
import time
from uuid import uuid4

from sqlalchemy import text

from aedrova_site.credential_patterns import credential_rules
from aedrova_site.store import Denied

KINDS = (
    "task_assigned",
    "task_started",
    "plan",
    "action",
    "finding",
    "deliverable",
    "task_completed",
    "task_failed",
    "task_blocked",
    "decision",
    "build_started",
    "build_completed",
    "build_failed",
    "monitor_update",
)
DAY = 86400

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS workspace_activity (
        id TEXT PRIMARY KEY, workspace TEXT NOT NULL, actor_kind TEXT NOT NULL,
        actor TEXT NOT NULL, kind TEXT NOT NULL, task TEXT, summary TEXT NOT NULL,
        details TEXT NOT NULL DEFAULT '{}', refs TEXT NOT NULL DEFAULT '[]',
        visible_to TEXT NOT NULL DEFAULT 'workspace', created BIGINT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS workspace_activity_recent ON workspace_activity(workspace,created)",
    "CREATE INDEX IF NOT EXISTS workspace_activity_task ON workspace_activity(task)",
]
POSTGRES_SCHEMA = [
    "CREATE INDEX IF NOT EXISTS workspace_activity_search ON workspace_activity "
    "USING GIN (to_tsvector('simple', summary || ' ' || details))",
]


def _row(row):
    item = dict(row)
    item["details"] = json.loads(item["details"] or "{}")
    item["refs"] = json.loads(item["refs"] or "[]")
    return item


def _check_visibility(visible_to):
    if visible_to == "workspace":
        return
    scope, _, ident = str(visible_to).partition(":")
    if scope not in ("user", "channel") or not ident:
        raise ValueError(f"Unknown activity visibility: {visible_to}")


class Activity:
    def __init__(self, store, *, clock=time.time):
        self.store, self.clock = store, clock
        with store.tx() as db:
            if self.postgres:
                db.execute(text("SELECT pg_advisory_xact_lock(73114012)"))
            for statement in SCHEMA + (POSTGRES_SCHEMA if self.postgres else []):
                db.execute(text(statement))

    @property
    def postgres(self):
        return self.store.engine.dialect.name == "postgresql"

    def now(self):
        return int(self.clock())

    def record(
        self,
        workspace,
        actor_kind,
        actor,
        kind,
        summary,
        *,
        task=None,
        details=None,
        refs=(),
        visible_to="workspace",
    ):
        if kind not in KINDS:
            raise ValueError(f"Unknown activity kind: {kind}")
        _check_visibility(visible_to)
        summary = str(summary).strip()
        if not summary:
            raise ValueError("An activity entry needs a summary.")
        details_text = json.dumps(details or {}, sort_keys=True, default=str)
        refs_text = json.dumps([str(ref) for ref in refs])
        if credential_rules("\n".join((summary, details_text, refs_text)).encode()):
            raise Denied("Activity entries cannot contain credentials.")
        values = dict(
            id=str(uuid4()),
            workspace=workspace,
            actor_kind=actor_kind,
            actor=actor,
            kind=kind,
            task=task,
            summary=summary,
            details=details_text,
            refs=refs_text,
            visible_to=visible_to,
            created=self.now(),
        )
        with self.store.tx() as db:
            db.execute(
                text(
                    "INSERT INTO workspace_activity (id, workspace, actor_kind, actor, kind, "
                    "task, summary, details, refs, visible_to, created) VALUES (:id, "
                    ":workspace, :actor_kind, :actor, :kind, :task, :summary, :details, "
                    ":refs, :visible_to, :created)"
                ),
                values,
            )
        return _row(values)

    def _visible(self, workspace, user, channels):
        """WHERE clause and parameters limiting rows to what this caller may read."""
        params = {"w": workspace, "me": f"user:{user}"}
        allowed = ["visible_to='workspace'", "visible_to=:me"]
        names = []
        for index, channel in enumerate(dict.fromkeys(str(c) for c in channels if c)):
            params[f"c{index}"] = f"channel:{channel}"
            names.append(f":c{index}")
        if names:
            allowed.append(f"visible_to IN ({', '.join(names)})")
        return f"workspace=:w AND ({' OR '.join(allowed)})", params

    def search(self, workspace, user, query, *, days=30, limit=8, channels=()):
        words = [word.lower() for word in re.findall(r"\w+", str(query or ""))]
        if not words:
            return []
        where, params = self._visible(workspace, user, channels)
        params["since"] = self.now() - int(days) * DAY
        params["limit"] = max(1, min(int(limit), 50))
        if self.postgres:
            params["q"] = " ".join(words)
            match = (
                "to_tsvector('simple', summary || ' ' || details) @@ plainto_tsquery('simple', :q)"
            )
        else:
            clauses = []
            for index, word in enumerate(words):
                escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                params[f"q{index}"] = f"%{escaped}%"
                clauses.append(
                    f"(LOWER(summary) LIKE :q{index} ESCAPE '\\' "
                    f"OR LOWER(details) LIKE :q{index} ESCAPE '\\')"
                )
            match = " AND ".join(clauses)
        sql = (
            f"SELECT * FROM workspace_activity WHERE {where} AND created>=:since "
            f"AND {match} ORDER BY created DESC, id LIMIT :limit"
        )
        with self.store.tx(write=False) as db:
            return [_row(row) for row in db.execute(text(sql), params).mappings()]

    def recent(self, workspace, user, *, limit=20, channels=()):
        where, params = self._visible(workspace, user, channels)
        params["limit"] = max(1, min(int(limit), 200))
        sql = (
            f"SELECT * FROM workspace_activity WHERE {where} ORDER BY created DESC, id LIMIT :limit"
        )
        with self.store.tx(write=False) as db:
            return [_row(row) for row in db.execute(text(sql), params).mappings()]
