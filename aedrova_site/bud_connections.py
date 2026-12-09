"""Multiple private, revocable resource grants for a shared Bud identity."""

import hashlib
import json
import time
from uuid import UUID, uuid4

from fastapi import Request
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import inspect, text

from aedrova_site.bud_providers import CATALOG, ReadProvider, descriptor, validate_resource
from aedrova_site.bud_tools import actions
from aedrova_site.store import Denied

BUFFER_HISTORY = "recent_published_posts"
DIRECT_SOCIAL = frozenset({"instagram", "tiktok"})
SCHEMA = """CREATE TABLE IF NOT EXISTS bud_connections (
 id TEXT PRIMARY KEY, dot TEXT NOT NULL, workspace TEXT NOT NULL, user_id TEXT NOT NULL,
 provider TEXT NOT NULL, resource TEXT NOT NULL, dot_version INTEGER NOT NULL,
 secret TEXT NOT NULL, expires BIGINT NOT NULL, synced BIGINT NOT NULL DEFAULT 0,
 status TEXT NOT NULL DEFAULT 'Connected', scopes TEXT NOT NULL DEFAULT '',
 UNIQUE(dot,user_id,provider,resource))"""


def granted_scopes(oauth):
    """Sorted scopes from an OAuth envelope; a string may be space or comma separated."""
    value = oauth.get("scopes") if isinstance(oauth, dict) else None
    if isinstance(value, str):
        value = value.replace(",", " ").split()
    return sorted({str(item) for item in value or () if str(item).strip()})


class BudConnections:
    def __init__(self, dots, *, transport=None):
        self.dots, self.store, self.transport = dots, dots.store, transport
        from aedrova_site.research import Research

        self.research = Research(dots.config, self.store, dots.identity, transport=transport)
        self.providers = {
            key: ReadProvider(key, transport=transport) for key in CATALOG if key != "github"
        }

        self.providers["github"] = dots.providers["github"]
        with self.store.tx() as db:
            if self.store.engine.dialect.name == "postgresql":
                db.execute(text("SELECT pg_advisory_xact_lock(73114012)"))
            db.execute(text(SCHEMA))
            columns = {column["name"] for column in inspect(db).get_columns("bud_connections")}
            if "status" not in columns:
                db.execute(
                    text(
                        "ALTER TABLE bud_connections ADD COLUMN status "
                        "TEXT NOT NULL DEFAULT 'Connected'"
                    )
                )
            if "scopes" not in columns:
                db.execute(
                    text("ALTER TABLE bud_connections ADD COLUMN scopes TEXT NOT NULL DEFAULT ''")
                )
            db.execute(
                text(
                    "CREATE INDEX IF NOT EXISTS bud_connections_scope "
                    "ON bud_connections(workspace,dot,user_id)"
                )
            )

    def close(self):
        self.research.client.close()
        if hasattr(self, "social"):
            self.social.close()
        if hasattr(self, "oauth"):
            self.oauth.close()
        for key, provider in self.providers.items():
            if key != "github":
                provider.close()

    def rows(self, dot, user, *, prune=True):
        """prune=False keeps expired grants so callers can explain why a tool is blocked."""
        with self.store.tx() as db:
            if prune:
                db.execute(
                    text("DELETE FROM bud_connections WHERE expires<:t"), {"t": int(time.time())}
                )
            rows = (
                db.execute(
                    text(
                        "SELECT * FROM bud_connections WHERE dot=:d AND workspace=:w AND user_id=:u"
                    ),
                    {"d": dot["id"], "w": dot["workspace_id"], "u": user},
                )
                .mappings()
                .all()
            )
        return [dict(r) for r in rows]

    def listing(self, dot, user):
        result = []
        for r in self.rows(dot, user):
            scope = self.history_scope(r)
            tools = CATALOG[r["provider"]][4]
            if scope:
                tools = {
                    **tools,
                    BUFFER_HISTORY: "Recent published captions from selected channels",
                }
            result.append(
                {
                    "id": r["id"],
                    "provider": r["provider"],
                    "resource": r["resource"],
                    "expires": r["expires"],
                    "last_sync": r["synced"],
                    "status": r["status"]
                    if r["dot_version"] == dot["version"]
                    else "Needs authorization",
                    "tools": tools,
                    "actions": actions(r, self.dots.config),
                    "version": self.connection_version(r, scope),
                }
            )
        return result

    def shows_in_catalog(self, provider):
        if provider == "buffer":
            return self.dots.config.social_publishing_enabled
        return not (self.dots.config.buffer_primary_social and provider in DIRECT_SOCIAL)

    def history_scope(self, grant):
        if (
            grant["provider"] == "buffer"
            and self.dots.config.social_publishing_enabled
            and hasattr(self, "social")
        ):
            return self.social.context_scope(grant["id"])
        return {}

    @staticmethod
    def connection_version(grant, scope):
        if not scope:
            return grant["id"]
        revision = json.dumps(scope, sort_keys=True)
        return hashlib.sha256((grant["id"] + revision).encode()).hexdigest()

    def connect(
        self,
        session,
        workspace,
        dot_id,
        provider,
        resource,
        credential,
        hours,
        *,
        oauth=None,
        expected_version=None,
    ):
        dot, user = self.dots.dot(session, workspace, dot_id)
        dot = dict(dot)
        if provider in DIRECT_SOCIAL and not self.shows_in_catalog(provider):
            raise Denied("Connect Instagram and TikTok through Buffer.")
        if provider == "buffer" and (not isinstance(oauth, dict) or oauth.get("kind") != "oauth"):
            raise Denied(
                "Connect Buffer through account sign-in; personal API keys are not accepted."
            )
        if expected_version is not None and dot["version"] != expected_version:
            raise Denied("Bud settings changed during authorization. Try again.")
        resource = validate_resource(provider, resource)
        if not 8 <= len(credential) <= 4096 or any(c.isspace() for c in credential):
            raise Denied("Enter a valid access token without spaces.")
        if not 1 <= hours <= 2160:
            raise Denied("Choose an access lifetime from 1 hour to 90 days.")

        for tool in (
            ()
            if provider == "search"
            and isinstance(oauth, dict)
            and oauth.get("kind") == "openai_search"
            and self.research.available
            else CATALOG[provider][4]
        ):
            self.read(
                provider,
                credential,
                resource,
                tool,
                oauth=oauth if provider in {"vercel", "search"} else bool(oauth),
            )
        fresh, fresh_user = self.dots.dot(session, workspace, dot_id)
        if fresh["version"] != dot["version"] or fresh_user != user:
            raise Denied("Bud settings changed during authorization. Try again.")
        connection_id = str(uuid4())
        with self.store.tx() as db:
            if self.store.engine.dialect.name == "postgresql":
                lock = int(hashlib.sha256((dot_id + user).encode()).hexdigest()[:15], 16)
                db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": lock})
            count = db.execute(
                text("SELECT count(*) FROM bud_connections WHERE dot=:d AND user_id=:u"),
                {"d": dot_id, "u": user},
            ).scalar()
            existing = db.execute(
                text(
                    "SELECT id FROM bud_connections WHERE dot=:d AND user_id=:u "
                    "AND provider=:p AND resource=:r"
                ),
                {"d": dot_id, "u": user, "p": provider, "r": resource},
            ).scalar()
            if count >= 12 and not existing:
                raise Denied("Each Bud supports up to 12 connected resources per account.")
            db.execute(
                text(
                    "INSERT INTO bud_connections(id,dot,workspace,user_id,provider,resource,"
                    "dot_version,secret,expires,scopes) VALUES(:id,:d,:w,:u,:p,:r,:v,:s,:e,:sc) "
                    "ON CONFLICT(dot,user_id,provider,resource) DO UPDATE SET "
                    "id=:id,dot_version=:v,secret=:s,expires=:e,synced=0,status='Connected',"
                    "scopes=:sc"
                ),
                {
                    "id": connection_id,
                    "d": dot_id,
                    "w": workspace,
                    "u": user,
                    "p": provider,
                    "r": resource,
                    "v": dot["version"],
                    "s": self.store.cipher.encrypt(
                        (json.dumps(oauth) if oauth else credential).encode()
                    ).decode(),
                    "e": int(time.time()) + hours * 3600,
                    "sc": " ".join(granted_scopes(oauth)),
                },
            )
        self.dots.audit(dot, user, "connector_authorized:" + provider)
        return {"connected": True, "id": connection_id}

    def managed_search(self, session, workspace, dot_id, topic, hours):
        dot, user = self.dots.dot(session, workspace, dot_id)
        key = (
            "server-managed-research"
            if self.research.available
            else self.dots.config.search_bud_key
        )
        if not key:
            raise Denied("Aedrova Search needs owner setup before it is available.")
        return self.connect(
            session,
            workspace,
            dot_id,
            "search",
            topic,
            key,
            hours,
            oauth={
                "kind": "openai_search" if self.research.available else "managed_search",
                "workspace": workspace,
                "user": user,
            },
            expected_version=dot["version"],
        )

    def read(self, provider, access, resource, tool, *, oauth=False):
        if (
            provider == "search"
            and isinstance(oauth, dict)
            and oauth.get("kind") in {"managed_search", "openai_search"}
        ):
            self.store.rate_limit(
                "managed-search-global",
                limit=self.dots.config.search_bud_daily_limit,
                seconds=86400,
            )
            self.store.rate_limit(
                "managed-search-workspace:" + oauth["workspace"],
                limit=self.dots.config.search_bud_workspace_daily_limit,
                seconds=86400,
            )
            if oauth["kind"] == "openai_search":
                if tool != "search":
                    raise Denied("This Bud cannot use the selected tool.")
                return self.research.search(
                    oauth["session"],
                    oauth["workspace"],
                    oauth["user"],
                    resource,
                    run_token=oauth.get("run_token"),
                )
            return self.providers[provider].execute(access, resource, tool)
        if provider == "github" or not oauth:
            return self.providers[provider].execute(access, resource, tool)
        return self.providers[provider].execute(
            access, resource, tool, oauth=oauth if provider == "vercel" else True
        )

    def grant_kind(self, grant):
        """The kind of a search grant (``openai_search`` or ``managed_search``), or None.

        Only the kind leaves this method; tokens are handed out by ``access`` alone."""
        if grant["provider"] != "search":
            return None
        secret = self.store.cipher.decrypt(grant["secret"].encode()).decode()
        if not secret.startswith("{"):
            return None
        return json.loads(secret).get("kind")

    def access(self, grant, *, force=False):
        """Serialize token rotation without ever recreating a disconnected grant."""
        if grant["provider"] == "buffer":
            from aedrova_site.social.tokens import access

            return access(self, grant, force=force)
        secret = self.store.cipher.decrypt(grant["secret"].encode()).decode()
        if not secret.startswith("{"):
            return grant, secret, False
        envelope = json.loads(secret)
        if envelope.get("kind") == "openai_search":
            if force or not self.research.available:
                raise Denied("Aedrova live research is unavailable. Try again later.")
            return grant, "server-managed-research", envelope
        if envelope.get("kind") == "managed_search":
            if force or not self.dots.config.search_bud_key:
                raise Denied("Aedrova Search is unavailable. Try again later.")
            return grant, self.dots.config.search_bud_key, envelope
        if not force and envelope["token_expires"] > int(time.time()) + 60:
            return grant, envelope["access"], envelope if grant["provider"] == "vercel" else True

        with self.store.tx() as db:
            suffix = " FOR UPDATE" if self.store.engine.dialect.name == "postgresql" else ""
            current = (
                db.execute(
                    text("SELECT * FROM bud_connections WHERE id=:i" + suffix), {"i": grant["id"]}
                )
                .mappings()
                .first()
            )
            if (
                not current
                or current["secret"] != grant["secret"]
                or current["expires"] <= int(time.time())
            ):
                if current and current["expires"] > int(time.time()):
                    latest = json.loads(self.store.cipher.decrypt(current["secret"].encode()))
                    return (
                        dict(current),
                        latest["access"],
                        latest if grant["provider"] == "vercel" else True,
                    )
                raise Denied("Needs authorization")
            if not envelope["refresh"]:
                raise Denied("Needs authorization")
            refreshed = self.oauth.token(grant["provider"], refresh=envelope["refresh"])
            if (
                grant["provider"] in {"tiktok", "stripe", "instagram"}
                and refreshed.get("actor") != grant["resource"]
            ):
                raise Denied("Needs authorization")
            encoded = self.store.cipher.encrypt(json.dumps(refreshed).encode()).decode()
            result = db.execute(
                text("UPDATE bud_connections SET secret=:s WHERE id=:i AND secret=:old"),
                {"s": encoded, "i": grant["id"], "old": grant["secret"]},
            )
            if result.rowcount != 1:
                raise Denied("Needs authorization")
            grant = {**grant, "secret": encoded}
        return grant, refreshed["access"], refreshed if grant["provider"] == "vercel" else True

    def disconnect(self, session, workspace, dot_id, connection_id):
        dot, user = self.dots.dot(session, workspace, dot_id)
        with self.store.tx() as db:
            result = db.execute(
                text(
                    "DELETE FROM bud_connections WHERE id=:id AND dot=:d "
                    "AND workspace=:w AND user_id=:u"
                ),
                {"id": str(UUID(connection_id)), "d": dot_id, "w": workspace, "u": user},
            )
        if result.rowcount != 1:
            raise Denied("This connection is no longer available to your account.")
        self.dots.audit(dot, user, "connector_disconnected")

        return {"disconnected": True, "provider_revoked": False}

    def execute(self, session, workspace, dot_id, composite, *, run_token=None):
        dot, user = self.dots.dot(session, workspace, dot_id)
        connection_id, _, tool = composite.partition(".")
        try:
            connection_id = str(UUID(connection_id))
        except ValueError:
            raise Denied("Invalid connector selection.") from None
        grant = next((r for r in self.rows(dot, user) if r["id"] == connection_id), None)
        if (
            not grant
            or grant["dot_version"] != dot["version"]
            or grant["status"] not in {"Connected", "Error"}
        ):
            raise Denied("Needs authorization")
        scope = self.history_scope(grant)
        history = grant["provider"] == "buffer" and tool == BUFFER_HISTORY
        if history and not scope:
            raise Denied("Enable published captions for selected channels in Social.")

        def read_grant():
            if history:
                return self.social.published_context(grant, secret, scope)
            return self.read(grant["provider"], secret, grant["resource"], tool, oauth=oauth)

        try:
            grant, secret, oauth = self.access(grant)
            if isinstance(oauth, dict) and oauth.get("kind") == "openai_search":
                oauth = {**oauth, "session": session, "run_token": run_token}
            try:
                evidence = read_grant()
            except Denied as error:
                if not oauth or str(error) != "Needs authorization":
                    raise
                grant, secret, oauth = self.access(grant, force=True)
                evidence = read_grant()
        except Denied as exc:
            state = str(exc) if str(exc) in {"Needs authorization", "Permission issue"} else "Error"
            if not history or state != "Error":
                with self.store.tx() as db:
                    db.execute(
                        text(
                            "UPDATE bud_connections SET status=:s WHERE id=:id AND user_id=:u "
                            "AND secret=:secret"
                        ),
                        {"s": state, "id": connection_id, "u": user, "secret": grant["secret"]},
                    )
            self.dots.audit(dot, user, "connector_failed:" + grant["provider"] + ":" + tool)
            raise
        if oauth and grant["provider"] != "search":
            envelope = json.loads(self.store.cipher.decrypt(grant["secret"].encode()))
            serialized = json.dumps(evidence)
            if any(envelope.get(k) and envelope[k] in serialized for k in ("access", "refresh")):
                raise Denied("Provider data contains sensitive credentials and was withheld.")
        fresh, fresh_user = self.dots.dot(session, workspace, dot_id)
        current = next((r for r in self.rows(fresh, fresh_user) if r["id"] == connection_id), None)
        if (
            not current
            or fresh["version"] != dot["version"]
            or current["secret"] != grant["secret"]
            or self.history_scope(current) != scope
        ):
            raise Denied("The connector was disconnected while working. Retry your request.")
        now = int(time.time())
        with self.store.tx() as db:
            db.execute(
                text(
                    "UPDATE bud_connections SET synced=:t,status='Connected' "
                    "WHERE id=:id AND user_id=:u"
                ),
                {"t": now, "id": connection_id, "u": user},
            )
        self.dots.audit(dot, user, "connector_read:" + grant["provider"] + ":" + tool)
        return {
            **evidence,
            "dot": dot_id,
            "name": dot["name"],
            "dot_version": dot["version"],
            "connection_id": connection_id,
            "connection_version": self.connection_version(grant, scope),
            "provider": grant["provider"],
            "resource": grant["resource"],
            "tool": tool,
            "fetched_at": now,
            "citation": "bud:" + dot_id + ":" + connection_id + ":" + tool,
        }


class ConnectionBody(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: UUID
    dot: UUID
    provider: str = Field(min_length=1, max_length=40)
    resource: str = Field(min_length=1, max_length=200)
    credential: SecretStr
    hours: int = Field(default=24, ge=1, le=2160, strict=True)


class DisconnectBody(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: UUID
    dot: UUID
    connection: UUID


class SearchBody(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: UUID
    dot: UUID
    topic: str = Field(min_length=3, max_length=200)
    hours: int = Field(default=24, ge=1, le=2160, strict=True)


def install(app, dots, auth):
    service = BudConnections(dots)
    dots.connections = service
    from aedrova_site.bud_oauth import PROVIDERS
    from aedrova_site.bud_oauth import install as install_oauth

    install_oauth(app, service, auth)
    from aedrova_site.social.service import install as install_social

    install_social(app, service, auth)

    @app.get("/api/buds/connectors")
    def catalog(request: Request):
        dots.identity.user(auth(request))
        return {
            "providers": [
                {
                    **descriptor(key),
                    "available": dots.config.dots_enabled,
                    "oauth_available": service.oauth.available(key),
                    "oauth_supported": key in PROVIDERS,
                    "oauth_setup_hint": service.oauth.setup_hint(key),
                    "managed_available": key == "search"
                    and (service.research.available or bool(dots.config.search_bud_key))
                    and dots.config.dots_enabled,
                }
                for key in CATALOG
                if service.shows_in_catalog(key)
            ]
        }

    @app.get("/api/buds/connections")
    def connections(request: Request, workspace: UUID, dot: UUID):
        row, user = dots.dot(auth(request), str(workspace), str(dot))
        return {"items": service.listing(row, user)}

    @app.post("/api/buds/connections")
    def connect(request: Request, body: ConnectionBody):
        token = auth(request, change=True)
        dots.store.rate_limit("bud-connect:" + hashlib.sha256(token.encode()).hexdigest(), limit=10)
        return service.connect(
            token,
            str(body.workspace),
            str(body.dot),
            body.provider,
            body.resource,
            body.credential.get_secret_value(),
            body.hours,
        )

    @app.post("/api/buds/connections/search")
    def managed_search(request: Request, body: SearchBody):
        session = auth(request, change=True)
        dots.store.rate_limit(
            "bud-search-connect:" + hashlib.sha256(session.encode()).hexdigest(), limit=10
        )
        return service.managed_search(
            session, str(body.workspace), str(body.dot), body.topic, body.hours
        )

    @app.post("/api/buds/connections/disconnect")
    def disconnect(request: Request, body: DisconnectBody):
        return service.disconnect(
            auth(request, change=True), str(body.workspace), str(body.dot), str(body.connection)
        )
