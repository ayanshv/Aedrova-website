"""Shared workspace activity log: the main agent and every Bud record work here and search it
before starting, so nobody repeats work. Visibility is enforced in every read."""

import json
import re
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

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
    "handoff_offered",
    "duplicate_avoided",
    "delegated",
    "part_done",
    "tool_drift",
)
DAY = 86400
ACTOR_KINDS = ("main", "bud", "person")
STOPWORDS = frozenset(
    "the and for with from that this last into over about what when where which who how "
    "are was were has have had not but you your our all any can out off its".split()
)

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


def search_words(query):
    """Lowercase letter/digit words worth matching; short words and stopwords are dropped."""
    words = re.findall(r"[^\W_]+", str(query or "").lower())
    return list(dict.fromkeys(w for w in words if len(w) >= 3 and w not in STOPWORDS))


def _require_user(user):
    if not user or not str(user).strip():
        raise ValueError("Reading activity needs the calling user.")


def _check_visibility(visible_to):
    if visible_to == "workspace":
        return
    scope, _, ident = str(visible_to).partition(":")
    if scope not in ("user", "channel") or not ident.strip():
        raise ValueError(f"Unknown activity visibility: {visible_to}")


class Activity:
    def __init__(self, store, *, clock=time.time):
        self.store, self.clock = store, clock
        with store.tx() as db:
            if self.postgres:
                db.execute(text("SELECT pg_advisory_xact_lock(73114014)"))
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
        key=None,
    ):
        """Add one entry. With ``key``, the entry is written at most once: a repeat with the
        same key (a resumed task recording the same event) is ignored."""
        if kind not in KINDS:
            raise ValueError(f"Unknown activity kind: {kind}")
        if actor_kind not in ACTOR_KINDS:
            raise ValueError(f"Unknown activity actor kind: {actor_kind}")
        _check_visibility(visible_to)
        summary = str(summary).strip()
        if not summary:
            raise ValueError("An activity entry needs a summary.")
        details_text = json.dumps(details or {}, sort_keys=True, default=str, ensure_ascii=False)
        refs_text = json.dumps([str(ref) for ref in refs], ensure_ascii=False)
        if credential_rules("\n".join((summary, details_text, refs_text)).encode()):
            raise Denied("Activity entries cannot contain credentials.")
        values = dict(
            id=str(uuid5(NAMESPACE_URL, "aedrova:activity:" + key)) if key else str(uuid4()),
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
                    ":refs, :visible_to, :created) ON CONFLICT (id) DO NOTHING"
                ),
                values,
            )
        return _row(values)

    def _visible(self, workspace, user, channels, actor=None, private=True):
        """WHERE clause and parameters limiting rows to what this caller may read.

        ``private=False`` leaves out what is visible to this one person: a channel task reads
        only what the workspace or its channel may see."""
        params = {"w": workspace, "me": f"user:{user}"}
        allowed = ["visible_to='workspace'"] + (["visible_to=:me"] if private else [])
        names = []
        for index, channel in enumerate(dict.fromkeys(str(c) for c in channels if c)):
            params[f"c{index}"] = f"channel:{channel}"
            names.append(f":c{index}")
        if names:
            allowed.append(f"visible_to IN ({', '.join(names)})")
        where = f"workspace=:w AND ({' OR '.join(allowed)})"
        if actor is not None:
            where += " AND actor_kind='bud' AND actor=:actor"
            params["actor"] = str(actor)
        return where, params

    def search(
        self, workspace, user, query, *, days=30, limit=8, channels=(), actor=None, private=True
    ):
        """Entries matching any query word, ranked by how many words match, newest first."""
        _require_user(user)
        words = search_words(query)
        if not words:
            return []
        where, params = self._visible(workspace, user, channels, actor, private)
        params["since"] = self.now() - int(days) * DAY
        params["limit"] = max(1, min(int(limit), 50))
        if self.postgres:
            params["q"] = " | ".join(words)
            document = "to_tsvector('simple', summary || ' ' || details)"
            sql = (
                f"SELECT * FROM (SELECT *, ts_rank({document}, to_tsquery('simple', :q)) "
                f"AS score FROM workspace_activity WHERE {where} AND created>=:since "
                f"AND {document} @@ to_tsquery('simple', :q)) AS hits "
                "ORDER BY score DESC, created DESC, id LIMIT :limit"
            )
        else:
            cases = []
            for index, word in enumerate(words):
                # search_words yields only letters and digits, so no LIKE escaping is needed.
                params[f"q{index}"] = f"%{word}%"
                cases.append(
                    f"CASE WHEN LOWER(summary || ' ' || details) LIKE :q{index} THEN 1 ELSE 0 END"
                )
            sql = (
                f"SELECT * FROM (SELECT *, ({' + '.join(cases)}) AS score "
                f"FROM workspace_activity WHERE {where} AND created>=:since) AS hits "
                "WHERE score>0 ORDER BY score DESC, created DESC, id LIMIT :limit"
            )
        with self.store.tx(write=False) as db:
            rows = [dict(row) for row in db.execute(text(sql), params).mappings()]
        for row in rows:
            row.pop("score", None)
        return [_row(row) for row in rows]

    def shared(self, workspace, kind, *, actor=None, before=None, limit=20):
        """Entries of one kind that the whole workspace can read, newest first.

        For background work with no reader of its own, such as a Bud's daily updates.
        ``actor`` limits them to one actor; ``before`` to entries created at or before then."""
        if kind not in KINDS:
            raise ValueError(f"Unknown activity kind: {kind}")
        params = {"w": workspace, "kind": kind, "limit": max(1, min(int(limit), 200))}
        sql = "SELECT * FROM workspace_activity WHERE workspace=:w AND kind=:kind"
        sql += " AND visible_to='workspace'"
        if actor is not None:
            sql += " AND actor=:actor"
            params["actor"] = str(actor)
        if before is not None:
            sql += " AND created<=:before"
            params["before"] = int(before)
        sql += " ORDER BY created DESC, id LIMIT :limit"
        with self.store.tx(write=False) as db:
            return [_row(row) for row in db.execute(text(sql), params).mappings()]

    def recent(self, workspace, user, *, limit=20, channels=(), actor=None, private=True):
        _require_user(user)
        where, params = self._visible(workspace, user, channels, actor, private)
        params["limit"] = max(1, min(int(limit), 200))
        sql = (
            f"SELECT * FROM workspace_activity WHERE {where} ORDER BY created DESC, id LIMIT :limit"
        )
        with self.store.tx(write=False) as db:
            return [_row(row) for row in db.execute(text(sql), params).mappings()]
