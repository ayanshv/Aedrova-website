"""One encrypted connection per workspace, provider and resource, shared by its Buds.

Secrets stay encrypted here; only ``BudConnections.access`` decrypts them."""

import hashlib
import logging
import time
from uuid import UUID, uuid4

from sqlalchemy import bindparam, inspect, text

from aedrova_site.bud_providers import RETIRED
from aedrova_site.store import Denied

LOG = logging.getLogger("aedrova.workspace_connections")
LOCK = 73114013
MEMBER_ROLES = frozenset({"owner", "admin", "member"})
LIMIT = 100
KINDS = frozenset({"oauth", "api_key", "token", "mcp", "browser"})
GUEST = "Guests can't manage workspace tools."
DENIED = "Only the person who connected this tool or a workspace admin can disconnect it."
FULL = "This workspace has reached 100 connected tools."
MIGRATION = "bud_connections"

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS workspace_connections (
 id TEXT PRIMARY KEY, workspace TEXT NOT NULL, provider TEXT NOT NULL, resource TEXT NOT NULL,
 connected_by TEXT NOT NULL, kind TEXT NOT NULL, secret TEXT NOT NULL, expires BIGINT NOT NULL,
 synced BIGINT NOT NULL DEFAULT 0, status TEXT NOT NULL DEFAULT 'Connected',
 scopes TEXT NOT NULL DEFAULT '', UNIQUE(workspace,provider,resource))""",
    """CREATE TABLE IF NOT EXISTS bud_tool_off (
 workspace TEXT NOT NULL, dot TEXT NOT NULL, provider TEXT NOT NULL,
 PRIMARY KEY(workspace,dot,provider))""",
    # Records one-time data migrations so a removed connection is never migrated back.
    """CREATE TABLE IF NOT EXISTS workspace_connection_migrations (
 name TEXT PRIMARY KEY, created BIGINT NOT NULL)""",
]

RETIRED_ROWS = text("DELETE FROM workspace_connections WHERE provider IN :retired").bindparams(
    bindparam("retired", expanding=True)
)
# Supabase grants made before it moved to its hosted MCP server hold management-API tokens
# the MCP server does not accept: people reconnect once. MCP rows are never touched.
REAUTHORIZE = text(
    "UPDATE workspace_connections SET status='Needs authorization' "
    "WHERE provider='supabase' AND kind<>'mcp' AND status<>'Needs authorization'"
)


class WorkspaceConnections:
    def __init__(self, store, *, functions=None, supabase_mcp=False):
        """``functions`` stands in for ``public.bud_task_authority`` where Postgres has none.

        Old Supabase grants are marked for reauthorization only once ``supabase_mcp`` is on;
        until then they keep their reads."""
        self.store, self.functions = store, functions
        with store.tx() as db:
            if store.engine.dialect.name == "postgresql":
                db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK})
            for statement in SCHEMA:
                db.execute(text(statement))
            db.execute(RETIRED_ROWS, {"retired": sorted(RETIRED)})
            done = db.execute(
                text("SELECT 1 FROM workspace_connection_migrations WHERE name=:n"),
                {"n": MIGRATION},
            ).first()
            if not done and not self.authority_available(db):
                # Without membership and Bud versions no grant can be trusted; try next start.
                LOG.warning("Workspace connection migration deferred: membership unavailable")
            elif not done:
                self.migrate_from_bud_connections(db)
                db.execute(
                    text("INSERT INTO workspace_connection_migrations VALUES(:n,:t)"),
                    {"n": MIGRATION, "t": int(time.time())},
                )
            # Every start, after the per-Bud migration (which may have been deferred), so a
            # grant it carries over later is caught too. Idempotent; never deletes.
            marked = db.execute(REAUTHORIZE).rowcount if supabase_mcp else 0
            if marked:
                LOG.info("Supabase connections needing reauthorization: %d", marked)

    def authority_available(self, db):
        if self.functions is not None:
            return True
        if self.store.engine.dialect.name != "postgresql":
            return False
        return bool(
            db.execute(
                text(
                    "SELECT has_function_privilege(to_regprocedure("
                    "'public.bud_task_authority(uuid,uuid,uuid)'),'EXECUTE')"
                )
            ).scalar()
        )

    def authority(self, db, workspace, user, dot):
        """{"role", "bud"} from the app's membership and Bud tables, as the worker reads them."""
        if self.functions is not None:
            return self.functions.bud_task_authority(workspace=workspace, user=user, dot=dot)
        try:
            for value in (workspace, user, dot):
                UUID(str(value))
        except ValueError:
            return None  # not an id the app could have issued
        return db.execute(
            text(
                "SELECT public.bud_task_authority("
                "CAST(:w AS uuid),CAST(:u AS uuid),CAST(:d AS uuid))"
            ),
            {"w": workspace, "u": user, "d": dot},
        ).scalar_one()

    def current(self, db, row, seen):
        """A grant carries over only while its maker is still a member and the Bud still has
        the version it was authorized for; before, reads were filtered by both."""
        key = (row["workspace"], row["user_id"], row["dot"])
        if key not in seen:
            seen[key] = self.authority(db, *key) or {}
        found = seen[key]
        if not found or found.get("role") not in MEMBER_ROLES:
            return False
        bud = found.get("bud") or {}
        return (
            str(bud.get("workspace_id")) == str(row["workspace"])
            and bud.get("version") == row["dot_version"]
        )

    def migrate_from_bud_connections(self, db):
        """Collapse live per-Bud grants into workspace rows; a working grant wins, then the newest.

        Grants of former members and of older Bud versions are skipped. Idempotent: existing
        workspace rows are kept. Returns the rows inserted."""
        if not inspect(db).has_table("bud_connections") or not self.authority_available(db):
            return 0
        seen = {}
        rows = (
            db.execute(
                text(
                    "SELECT * FROM bud_connections WHERE expires>:t AND provider NOT IN :retired "
                    "ORDER BY CASE WHEN status='Connected' THEN 0 ELSE 1 END, expires DESC, id"
                ).bindparams(bindparam("retired", expanding=True)),
                {"t": int(time.time()), "retired": sorted(RETIRED)},
            )
            .mappings()
            .all()
        )
        inserted = 0
        for row in rows:
            if not self.current(db, row, seen):
                continue
            # Per-Bud grants never recorded their kind and the secret stays sealed here:
            # granted scopes or Buffer mean account sign-in, anything else a pasted token.
            kind = "oauth" if row["scopes"] or row["provider"] == "buffer" else "token"
            result = db.execute(
                text(
                    "INSERT INTO workspace_connections(id,workspace,provider,resource,"
                    "connected_by,kind,secret,expires,synced,status,scopes) "
                    "VALUES(:id,:w,:p,:r,:u,:k,:s,:e,:sy,:st,:sc) "
                    "ON CONFLICT(workspace,provider,resource) DO NOTHING"
                ),
                {
                    "id": row["id"],
                    "w": row["workspace"],
                    "p": row["provider"],
                    "r": row["resource"],
                    "u": row["user_id"],
                    "k": kind,
                    "s": row["secret"],
                    "e": row["expires"],
                    "sy": row["synced"],
                    "st": row["status"],
                    "sc": row["scopes"],
                },
            )
            inserted += result.rowcount
        return inserted

    def rows(self, workspace, *, prune=True):
        """prune=False keeps expired grants so callers can explain why a tool is blocked."""
        with self.store.tx() as db:
            if prune:
                db.execute(
                    text("DELETE FROM workspace_connections WHERE expires<:t"),
                    {"t": int(time.time())},
                )
            rows = (
                db.execute(
                    text(
                        "SELECT * FROM workspace_connections WHERE workspace=:w "
                        "ORDER BY provider, resource"
                    ),
                    {"w": workspace},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def upsert(self, workspace, provider, resource, user, kind, secret, expires, scopes):
        """Store an already encrypted secret; reconnecting the same resource replaces it."""
        if kind not in KINDS:
            raise ValueError("Unknown connection kind")
        connection_id = str(uuid4())
        with self.store.tx() as db:
            if self.store.engine.dialect.name == "postgresql":
                lock = int(hashlib.sha256(workspace.encode()).hexdigest()[:15], 16)
                db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": lock})
            count = db.execute(
                text("SELECT count(*) FROM workspace_connections WHERE workspace=:w"),
                {"w": workspace},
            ).scalar()
            existing = db.execute(
                text(
                    "SELECT id FROM workspace_connections WHERE workspace=:w "
                    "AND provider=:p AND resource=:r"
                ),
                {"w": workspace, "p": provider, "r": resource},
            ).scalar()
            if count >= LIMIT and not existing:
                raise Denied(FULL)
            db.execute(
                text(
                    "INSERT INTO workspace_connections(id,workspace,provider,resource,"
                    "connected_by,kind,secret,expires,scopes) VALUES(:id,:w,:p,:r,:u,:k,:s,:e,:sc) "
                    "ON CONFLICT(workspace,provider,resource) DO UPDATE SET "
                    "id=:id,connected_by=:u,kind=:k,secret=:s,expires=:e,synced=0,"
                    "status='Connected',scopes=:sc"
                ),
                {
                    "id": connection_id,
                    "w": workspace,
                    "p": provider,
                    "r": resource,
                    "u": user,
                    "k": kind,
                    "s": secret,
                    "e": expires,
                    "sc": scopes,
                },
            )
        return connection_id

    def remove(self, workspace, connection_id, user, *, is_admin):
        with self.store.tx() as db:
            owner = db.execute(
                text("SELECT connected_by FROM workspace_connections WHERE id=:i AND workspace=:w"),
                {"i": connection_id, "w": workspace},
            ).scalar()
            if owner is None:
                raise Denied("This connection is no longer available in this workspace.")
            if owner != user and not is_admin:
                raise Denied(DENIED)
            db.execute(
                text("DELETE FROM workspace_connections WHERE id=:i AND workspace=:w"),
                {"i": connection_id, "w": workspace},
            )

    def set_off(self, workspace, dot_id, provider, off):
        with self.store.tx() as db:
            if off:
                db.execute(
                    text(
                        "INSERT INTO bud_tool_off(workspace,dot,provider) VALUES(:w,:d,:p) "
                        "ON CONFLICT(workspace,dot,provider) DO NOTHING"
                    ),
                    {"w": workspace, "d": dot_id, "p": provider},
                )
            else:
                db.execute(
                    text("DELETE FROM bud_tool_off WHERE workspace=:w AND dot=:d AND provider=:p"),
                    {"w": workspace, "d": dot_id, "p": provider},
                )

    def off(self, workspace, dot_id):
        with self.store.tx() as db:
            return set(
                db.execute(
                    text("SELECT provider FROM bud_tool_off WHERE workspace=:w AND dot=:d"),
                    {"w": workspace, "d": dot_id},
                ).scalars()
            )
