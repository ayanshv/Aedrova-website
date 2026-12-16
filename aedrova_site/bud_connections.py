"""Revocable resource grants shared by every Bud in a workspace.

``bud_connections`` holds the old per-Bud grants; it is kept only as the migration source."""

import hashlib
import json
import time
from uuid import UUID

from fastapi import Request
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import bindparam, inspect, text

from aedrova_site.bud_providers import (
    CATALOG,
    META,
    RETIRED,
    ReadProvider,
    connection_provider,
    descriptor,
    fits,
    is_browser,
    is_google,
    mcp_setup,
    validate_resource,
)
from aedrova_site.bud_roles import role_for
from aedrova_site.bud_tools import actions
from aedrova_site.bud_tools.mcp.auth import InvalidClient
from aedrova_site.google_files import GoogleFiles
from aedrova_site.store import Denied
from aedrova_site.workspace_connections import GUEST, WorkspaceConnections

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
    def __init__(self, dots, *, transport=None, functions=None):
        """``functions`` stands in for the app's membership lookup where Postgres has none."""
        self.dots, self.store, self.transport = dots, dots.store, transport
        from aedrova_site.research import Research

        self.research = Research(dots.config, self.store, dots.identity, transport=transport)
        self.providers = {
            key: ReadProvider(key, transport=transport)
            for key in CATALOG
            if key != "github" and not is_browser(key)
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
            db.execute(
                text("DELETE FROM bud_connections WHERE provider IN :retired").bindparams(
                    bindparam("retired", expanding=True)
                ),
                {"retired": sorted(RETIRED)},
            )
        self.workspace = WorkspaceConnections(
            self.store, functions=functions, supabase_mcp=dots.config.supabase_mcp
        )
        self.google_files = GoogleFiles(self.store)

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
        """Every connection in the Bud's workspace; callers verify membership first.

        prune=False keeps expired grants so callers can explain why a tool is blocked."""
        return self.workspace.rows(dot["workspace_id"], prune=prune)

    def member(self, session, workspace):
        """The workspace id and the signed-in member's id; raises unless they belong to it.

        Guests may not manage the workspace's shared tools."""
        from aedrova_site.dots import identifier

        self.dots.enabled()
        workspace = identifier(workspace)
        user = self.dots.identity.require(session, workspace)
        if user.get("workspace_role") == "guest":
            raise Denied(GUEST)
        return workspace, user["id"]

    def is_admin(self, session, workspace):
        """True for a workspace owner or admin, resolved as billing access is."""
        try:
            self.dots.identity.require(session, workspace, billing=True)
        except Denied:
            return False
        return True

    def audit(self, workspace, user, action, dot=None):
        """Bud actions are audited on the Bud; workspace actions on an empty Bud id."""
        self.dots.audit(dot or {"id": "", "workspace_id": workspace}, user, action)

    def item(self, r):
        scope = self.history_scope(r)
        tools = CATALOG[r["provider"]][4]
        if scope:
            tools = {**tools, BUFFER_HISTORY: "Recent published captions from selected channels"}
        return {
            "id": r["id"],
            "provider": r["provider"],
            "resource": r["resource"],
            "expires": r["expires"],
            "last_sync": r["synced"],
            "status": r["status"],
            "kind": r["kind"],
            "tools": tools,
            "actions": actions(r, self.dots.config),
            "version": self.connection_version(r, scope),
        }

    def refusal(self, dot, provider):
        """Why this Bud may not use the provider's tools, in the registry's words, or None."""
        name = CATALOG[provider][0] if provider in CATALOG else "This tool"
        if not fits(provider, role_for(dot.get("role"))):
            return name + " is not for this Bud."
        if provider in self.workspace.off(dot["workspace_id"], dot["id"]):
            return name + " is switched off for this Bud."
        return None

    def listing(self, dot, user, *, guest=False):
        """The workspace connections this Bud may use: none for a guest, and only providers
        that fit the Bud's role and that it has not switched off."""
        if guest:
            return []
        return [self.item(r) for r in self.rows(dot, user) if not self.refusal(dot, r["provider"])]

    def workspace_listing(self, session, workspace):
        workspace, user = self.member(session, workspace)
        admin = self.is_admin(session, workspace)
        return [
            {
                **self.item(r),
                "connected_by_me": r["connected_by"] == user,
                "can_disconnect": r["connected_by"] == user or admin,
            }
            for r in self.workspace.rows(workspace)
        ]

    def shows_in_catalog(self, provider):
        if provider == "google":
            return False
        if is_google(provider):
            return self.dots.config.google_docs_enabled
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
    ):
        """Per-Bud entry point kept for older desktops; the connection is the workspace's."""
        dot, _ = self.dots.dot(session, workspace, dot_id, guests=False)
        return self.connect_workspace(
            session, workspace, provider, resource, credential, hours, oauth=oauth, dot=dict(dot)
        )

    def connect_workspace(
        self, session, workspace, provider, resource, credential, hours, *, oauth=None, dot=None
    ):
        """Verify a credential with a real read, then share it with the workspace.

        ``dot`` only names the Bud the action is audited on."""
        workspace, user = self.member(session, workspace)
        if provider not in CATALOG:
            raise Denied("Choose a supported tool and resource.")
        if is_browser(provider):
            return self.connect_browser(
                workspace, user, provider, resource, credential, hours, oauth=oauth, dot=dot
            )
        api_key = META[provider].kind == "api_key"
        if api_key and oauth is not None:
            raise Denied(
                CATALOG[provider][0] + " connects with your own API key, not account sign-in."
            )
        if provider == "buffer" and (not isinstance(oauth, dict) or oauth.get("kind") != "oauth"):
            raise Denied(
                "Connect Buffer through account sign-in; personal API keys are not accepted."
            )
        mcp = META[provider].kind == "mcp"
        if mcp and mcp_setup(provider, self.dots.config):
            raise Denied(mcp_setup(provider, self.dots.config))
        if mcp and (not isinstance(oauth, dict) or oauth.get("kind") != "mcp"):
            raise Denied("Connect " + CATALOG[provider][0] + " through account sign-in.")
        resource = validate_resource(provider, resource)
        if not 8 <= len(credential) <= 4096 or any(c.isspace() for c in credential):
            raise Denied("Enter a valid access token without spaces.")
        if not 1 <= hours <= 2160:
            raise Denied("Choose an access lifetime from 1 hour to 90 days.")

        if mcp:
            self.list_mcp_tools(provider, credential, resource)
            tools = ()
        elif api_key:
            # The customer's own key: one real read proves it works without spending more.
            tools = list(CATALOG[provider][4])[:1]
        elif (
            provider == "search"
            and isinstance(oauth, dict)
            and oauth.get("kind") == "openai_search"
            and self.research.available
        ):
            tools = ()
        else:
            tools = CATALOG[provider][4]
        for tool in tools:
            self.read(
                provider,
                credential,
                resource,
                tool,
                oauth=oauth if provider in {"vercel", "search"} else bool(oauth),
            )
        _, fresh_user = self.member(session, workspace)
        if fresh_user != user:
            raise Denied("Your workspace access changed during authorization. Try again.")
        if api_key:
            kind, sealed = "api_key", json.dumps({"kind": "api_key", "key": credential})
        else:
            sealed_kind = oauth.get("kind") if isinstance(oauth, dict) else None
            kind = sealed_kind if sealed_kind in {"oauth", "mcp"} else "token"
            sealed = json.dumps(oauth) if oauth else credential
        connection_id = self.workspace.upsert(
            workspace,
            provider,
            resource,
            user,
            kind,
            self.store.cipher.encrypt(sealed.encode()).decode(),
            int(time.time()) + hours * 3600,
            " ".join(granted_scopes(oauth)),
        )
        self.audit(workspace, user, "connector_authorized:" + provider, dot)
        return {"connected": True, "id": connection_id}

    def connect_browser(
        self, workspace, user, provider, resource, credential, hours, *, oauth, dot
    ):
        """Add a tool a Bud opens in the person's own browser: no secret, no vendor call."""
        name = CATALOG[provider][0]
        if credential or oauth is not None:
            raise Denied(name + " opens in your browser. Add it without a password or token.")
        resource = validate_resource(provider, resource)
        if not 1 <= hours <= 2160:
            raise Denied("Choose an access lifetime from 1 hour to 90 days.")
        connection_id = self.workspace.upsert(
            workspace, provider, resource, user, "browser", "", int(time.time()) + hours * 3600, ""
        )
        self.audit(workspace, user, "connector_authorized:" + provider, dot)
        return {"connected": True, "id": connection_id}

    def list_mcp_tools(self, provider, token, resource):
        """Prove a new MCP sign-in works by listing the vendor's tools on the endpoint the
        connection will use (Supabase: its one project), else refuse it."""
        from aedrova_site.bud_tools.mcp.client import McpClient
        from aedrova_site.bud_tools.mcp.mapping import endpoint_for

        name = CATALOG[provider][0]
        url = endpoint_for(provider, {"resource": resource}, self.dots.config)
        try:
            McpClient(url, token, self.oauth.client).list_tools()
        except Denied:  # the reason may carry vendor text; the member needs only this
            raise Denied(
                name + " did not let Aedrova list its tools. Connect " + name + " again."
            ) from None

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

    def access(self, grant, *, force=False, fresh=60):
        """Serialize token rotation without ever recreating a disconnected grant.

        ``fresh`` is how many seconds an unexpired access token must still have left."""
        if is_browser(grant["provider"]):
            raise Denied("This Bud cannot use the selected tool.")  # nothing to decrypt
        if grant["provider"] == "buffer":
            from aedrova_site.social.tokens import access

            return access(self, grant, force=force)
        secret = self.store.cipher.decrypt(grant["secret"].encode()).decode()
        if not secret.startswith("{"):
            return grant, secret, False
        envelope = json.loads(secret)
        if envelope.get("kind") == "api_key":
            return grant, envelope["key"], False
        if envelope.get("kind") == "openai_search":
            if force or not self.research.available:
                raise Denied("Aedrova live research is unavailable. Try again later.")
            return grant, "server-managed-research", envelope
        if envelope.get("kind") == "managed_search":
            if force or not self.dots.config.search_bud_key:
                raise Denied("Aedrova Search is unavailable. Try again later.")
            return grant, self.dots.config.search_bud_key, envelope
        if not force and envelope["token_expires"] > int(time.time()) + fresh:
            return grant, envelope["access"], envelope if grant["provider"] == "vercel" else True

        stale = None  # an MCP registration to forget once the row lock is released
        with self.store.tx() as db:
            suffix = " FOR UPDATE" if self.store.engine.dialect.name == "postgresql" else ""
            current = (
                db.execute(
                    text("SELECT * FROM workspace_connections WHERE id=:i" + suffix),
                    {"i": grant["id"]},
                )
                .mappings()
                .first()
            )
            mcp = envelope.get("kind") == "mcp"
            if (
                not current
                or current["secret"] != grant["secret"]
                or current["expires"] <= int(time.time())
                or (mcp and current["status"] == "Needs authorization")
            ):
                if (
                    current
                    and current["expires"] > int(time.time())
                    and current["secret"] != grant["secret"]
                ):
                    latest = json.loads(self.store.cipher.decrypt(current["secret"].encode()))
                    return (
                        dict(current),
                        latest["access"],
                        latest if grant["provider"] == "vercel" else True,
                    )
                raise Denied("Needs authorization")
            if not envelope["refresh"]:
                raise Denied("Needs authorization")
            try:
                refreshed = self.oauth.token(
                    grant["provider"], refresh=envelope["refresh"], issuer=envelope.get("issuer")
                )
            except Denied as error:
                if not mcp or str(error) != "Needs authorization":
                    raise
                if isinstance(error, InvalidClient) and error.forget:
                    stale = error.forget
                # One refresh per expiry, still under the lock: mark the grant and commit so
                # nothing tries again until a member reconnects.
                db.execute(
                    text(
                        "UPDATE workspace_connections SET status='Needs authorization' "
                        "WHERE id=:i AND secret=:old"
                    ),
                    {"i": grant["id"], "old": grant["secret"]},
                )
                refreshed = None
            if refreshed is not None:
                if grant["provider"] == "stripe" and refreshed.get("actor") != grant["resource"]:
                    raise Denied("Needs authorization")
                encoded = self.store.cipher.encrypt(json.dumps(refreshed).encode()).decode()
                result = db.execute(
                    text("UPDATE workspace_connections SET secret=:s WHERE id=:i AND secret=:old"),
                    {"s": encoded, "i": grant["id"], "old": grant["secret"]},
                )
                if result.rowcount != 1:
                    raise Denied("Needs authorization")
                grant = {**grant, "secret": encoded}
        if stale:
            stale()
        if refreshed is None:
            raise Denied("Needs authorization")
        return grant, refreshed["access"], refreshed if grant["provider"] == "vercel" else True

    def long_lived_access(self, grant, seconds=600):
        """An access token with at least ``seconds`` left, and how many seconds it really has.

        For a browser that holds the token while a person works; the refresh token stays here."""
        grant, token, _ = self.access(grant, fresh=seconds)
        envelope = json.loads(self.store.cipher.decrypt(grant["secret"].encode()).decode())
        return token, max(0, int(envelope["token_expires"]) - int(time.time()))

    def disconnect(self, session, workspace, dot_id, connection_id):
        """Per-Bud entry point kept for older desktops."""
        dot, _ = self.dots.dot(session, workspace, dot_id, guests=False)
        return self.disconnect_workspace(session, workspace, connection_id, dot=dict(dot))

    def disconnect_workspace(self, session, workspace, connection_id, *, dot=None):
        workspace, user = self.member(session, workspace)
        try:
            connection_id = str(UUID(str(connection_id)))
        except ValueError:
            raise Denied("This connection is no longer available in this workspace.") from None
        self.workspace.remove(
            workspace, connection_id, user, is_admin=self.is_admin(session, workspace)
        )
        self.audit(workspace, user, "connector_disconnected", dot)
        return {"disconnected": True, "provider_revoked": False}

    def switched_off(self, session, workspace, dot_id):
        """Tools this Bud has switched off for itself. Guests may read them, not change them."""
        dot, _ = self.dots.dot(session, workspace, dot_id)
        return {"off": sorted(self.workspace.off(dot["workspace_id"], dot["id"]))}

    def switch(self, session, workspace, dot_id, provider, off):
        """Switch a workspace tool off (or back on) for one Bud; any member but a guest may."""
        dot, user = self.dots.dot(session, workspace, dot_id, guests=False)
        if provider not in CATALOG:
            raise Denied("Choose a supported tool.")
        self.workspace.set_off(dot["workspace_id"], dot["id"], provider, off)
        action = ("connector_off:" if off else "connector_on:") + provider
        self.audit(dot["workspace_id"], user, action, dot)
        return {"provider": provider, "off": off}

    def execute(self, session, workspace, dot_id, composite, *, run_token=None):
        dot, user = self.dots.dot(session, workspace, dot_id, guests=False)
        connection_id, _, tool = composite.partition(".")
        try:
            connection_id = str(UUID(connection_id))
        except ValueError:
            raise Denied("Invalid connector selection.") from None
        grant = next((r for r in self.rows(dot, user) if r["id"] == connection_id), None)
        if grant and is_browser(grant["provider"]):
            raise Denied("This Bud cannot use the selected tool.")
        if grant and META[grant["provider"]].kind == "mcp":
            # MCP tools run inside the Bud's tool loop; this route has no reader for them.
            raise Denied(
                CATALOG[grant["provider"]][0]
                + " tools run inside the Bud's work. Mention the Bud to use them."
            )
        refusal = grant and self.refusal(dot, grant["provider"])
        if refusal:
            raise Denied(refusal)
        if not grant or grant["status"] not in {"Connected", "Error"}:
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
                            "UPDATE workspace_connections SET status=:s "
                            "WHERE id=:id AND secret=:secret"
                        ),
                        {"s": state, "id": connection_id, "secret": grant["secret"]},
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
                text("UPDATE workspace_connections SET synced=:t,status='Connected' WHERE id=:id"),
                {"t": now, "id": connection_id},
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
    credential: SecretStr = SecretStr("")  # empty for a browser tool
    hours: int = Field(default=24, ge=1, le=2160, strict=True)


class WorkspaceConnectionBody(BaseModel):
    model_config = {"extra": "forbid"}
    provider: str = Field(min_length=1, max_length=40)
    resource: str = Field(min_length=1, max_length=200)
    credential: SecretStr = SecretStr("")  # empty for a browser tool
    hours: int = Field(default=24, ge=1, le=2160, strict=True)


class ToolSwitchBody(BaseModel):
    model_config = {"extra": "forbid"}
    off: bool = Field(strict=True)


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
    from aedrova_site.bud_oauth import PROVIDERS, is_mcp
    from aedrova_site.bud_oauth import install as install_oauth
    from aedrova_site.connection_confirmation import consent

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
                    "kind": META[key].kind,
                    "roles": dict(META[key].roles),
                    "home": META[key].home,
                    "consent": consent(key),
                    "available": dots.config.dots_enabled,
                    "oauth_available": service.oauth.available(key),
                    "oauth_supported": connection_provider(key) in PROVIDERS or is_mcp(key),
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
        row, user = dots.dot(auth(request), str(workspace), str(dot), guests=False)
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

    @app.get("/api/workspaces/{workspace}/connections")
    def workspace_connections(request: Request, workspace: UUID):
        return {"items": service.workspace_listing(auth(request), str(workspace))}

    @app.post("/api/workspaces/{workspace}/connections")
    def workspace_connect(request: Request, workspace: UUID, body: WorkspaceConnectionBody):
        token = auth(request, change=True)
        dots.store.rate_limit("bud-connect:" + hashlib.sha256(token.encode()).hexdigest(), limit=10)
        return service.connect_workspace(
            token,
            str(workspace),
            body.provider,
            body.resource,
            body.credential.get_secret_value(),
            body.hours,
        )

    @app.delete("/api/workspaces/{workspace}/connections/{connection}")
    def workspace_disconnect(request: Request, workspace: UUID, connection: UUID):
        return service.disconnect_workspace(
            auth(request, change=True), str(workspace), str(connection)
        )

    @app.get("/api/workspaces/{workspace}/buds/{dot}/tools")
    def workspace_tools_off(request: Request, workspace: UUID, dot: UUID):
        return service.switched_off(auth(request), str(workspace), str(dot))

    @app.put("/api/workspaces/{workspace}/buds/{dot}/tools/{provider}")
    def workspace_tool_switch(
        request: Request, workspace: UUID, dot: UUID, provider: str, body: ToolSwitchBody
    ):
        return service.switch(
            auth(request, change=True), str(workspace), str(dot), provider[:40], body.off
        )
