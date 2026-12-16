"""Confidential, resource-bound OAuth grants; tokens never leave the server."""

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from urllib.parse import urlencode
from uuid import UUID

import httpx
from fastapi import Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import text

from aedrova_site.bud_discovery import PICKERS, resources
from aedrova_site.bud_providers import (
    CATALOG,
    MCP_PINNED,
    MCP_RESOURCE,
    META,
    connection_provider,
    is_google,
    mcp_setup,
    validate_resource,
)
from aedrova_site.bud_tools.mcp.auth import MCP_ENDPOINTS, InvalidClient, McpAuth, endpoint
from aedrova_site.bud_tools.scopes import REQUESTED, WRITE_SCOPE, grantable_scopes, requested
from aedrova_site.connection_confirmation import TEMPLATES, confirmation
from aedrova_site.social.providers import BufferAdapter
from aedrova_site.store import Denied

PROVIDERS = {
    "buffer": (BufferAdapter.AUTHORIZE, BufferAdapter.TOKEN, REQUESTED["buffer"]),
    "stripe": (
        "https://marketplace.stripe.com/oauth/v2/authorize",
        "https://api.stripe.com/v1/oauth/token",
        "",
    ),
    "vercel": (
        "https://vercel.com/integrations/",
        "https://api.vercel.com/v2/oauth/access_token",
        "",
    ),
    "github": (
        "https://github.com/login/oauth/authorize",
        "https://github.com/login/oauth/access_token",
        REQUESTED["github"],
    ),
    "figma": (
        "https://www.figma.com/oauth",
        "https://api.figma.com/v1/oauth/token",
        REQUESTED["figma"],  # plus comment scopes while Figma writes are on
    ),
    "notion": (
        "https://api.notion.com/v1/oauth/authorize",
        "https://api.notion.com/v1/oauth/token",
        "",
    ),
    "google": (
        "https://accounts.google.com/o/oauth2/v2/auth",
        "https://oauth2.googleapis.com/token",
        REQUESTED["google"],
    ),
}
GOOGLE_ISSUERS = {"https://accounts.google.com", "accounts.google.com"}
GOOGLE_SCOPES = {
    "openid",
    "email",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/drive.file",
}
SCHEMA = """CREATE TABLE IF NOT EXISTS bud_oauth (
 id TEXT PRIMARY KEY, payload TEXT NOT NULL, expires BIGINT NOT NULL,
 status TEXT NOT NULL DEFAULT 'pending', connection_id TEXT NOT NULL DEFAULT '')"""


def workspace_of(payload):
    """Flows started before workspace binding stored only the Bud."""
    return payload.get("workspace") or payload["dot"]["workspace_id"]


def google_email(config, token):
    """The account email in Google's ``id_token``.

    The token came straight from Google's token endpoint over TLS, so its signature is not
    fetched; the audience, issuer and expiry are still checked."""
    try:
        segments = token.split(".")
        padded = segments[1] + "=" * (-len(segments[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
        email = claims["email"]
        valid = (
            claims["aud"] == config.google_bud_client_id
            and claims["iss"] in GOOGLE_ISSUERS
            and type(claims["exp"]) is int
            and claims["exp"] > time.time()
            and claims.get("email_verified", True) is True
            and isinstance(email, str)
        )
    except (AttributeError, IndexError, KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise Denied("Google did not confirm your account. Connect Google again.")
    return validate_resource("google", email.lower())


def is_mcp(provider):
    meta = META.get(provider)
    return meta is not None and meta.kind == "mcp"


def state_key(state):
    if not re.fullmatch(r"[A-Za-z0-9_-]{40,100}", state):
        raise Denied("Invalid authorization. Connect your tool again.")
    return hashlib.sha256(state.encode()).hexdigest()


def challenge(verifier):
    """The PKCE S256 code challenge for a verifier."""
    digest = hashlib.sha256(verifier.encode()).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def bearer(result, refresh, default_seconds):
    """Check a token response: one bearer access token, an optional refresh token, a sane expiry.

    Returns ``(access, refresh_token, seconds)``; a missing refresh keeps the one in use."""
    access = result.get("access_token", "")
    refresh_token = result.get("refresh_token", refresh or "")
    if (
        not isinstance(access, str)
        or not 8 <= len(access) <= 4096
        or any(c.isspace() for c in access)
        or str(result.get("token_type", "bearer")).lower() != "bearer"
        or not isinstance(refresh_token, str)
        or len(refresh_token) > 4096
        or any(c.isspace() for c in refresh_token)
    ):
        raise Denied("Unsupported authorization response.")
    seconds = result.get("expires_in", default_seconds)
    if type(seconds) is not int or not 1 <= seconds <= 31536000:
        raise Denied("Unsupported authorization expiry.")
    return access, refresh_token, seconds


class BudOAuth:
    def __init__(self, connections, *, transport=None):
        self.connections = connections
        self.dots, self.store = connections.dots, connections.store
        self.config = self.dots.config
        self.transport = transport
        self.client = httpx.Client(
            timeout=httpx.Timeout(12, connect=5),
            trust_env=False,
            follow_redirects=False,
            transport=transport,
        )
        with self.store.tx() as db:
            db.execute(text(SCHEMA))
        self.mcp = McpAuth(self.store, self.client)

    def close(self):
        self.client.close()

    def credentials(self, provider):
        if provider not in PROVIDERS:
            raise Denied("This connector uses a scoped access token.")
        prefix = "github_dot" if provider == "github" else provider + "_bud"
        return (
            getattr(self.config, prefix + "_client_id"),
            getattr(self.config, prefix + "_client_secret"),
        )

    def setup_hint(self, provider):
        if is_google(provider) and not self.config.google_docs_enabled:
            return "Google tools are not available yet."
        provider = connection_provider(provider)  # Docs, Slides and Sheets share one sign-in
        if self.config.buffer_primary_social and provider in {"instagram", "tiktok"}:
            return "Connect Instagram and TikTok through Buffer."
        if provider == "buffer" and not self.config.social_publishing_enabled:
            return "Social publishing is being prepared. Existing Bud conversations still work."
        if provider == "search":
            return (
                "Aedrova’s owner must configure managed web search before it is available. "
                "No separate customer login is needed."
            )
        if is_mcp(provider):
            if not self.config.dots_enabled or provider not in MCP_ENDPOINTS:
                return (
                    "The Aedrova owner must configure this provider’s OAuth app first. "
                    "Your Bud can be saved while account sign-in is set up."
                )
            if mcp_setup(provider, self.config):
                return mcp_setup(provider, self.config)
            if provider == "supabase" and not self.config.origin.startswith("https://"):
                return (
                    "Supabase requires an HTTPS callback. Aedrova’s owner must configure "
                    "the HTTPS connection service before account sign-in is available."
                )
            return ""
        if provider == "vercel" and not self.config.vercel_bud_slug:
            return "The Aedrova owner must register its Vercel integration first."
        if provider in {
            "stripe",
            "vercel",
            "buffer",
        } and not self.config.origin.startswith("https://"):
            return (
                provider.title() + " requires an HTTPS callback. Aedrova’s owner must configure "
                "the HTTPS connection service before account sign-in is available."
            )
        if (
            provider not in PROVIDERS
            or not self.config.dots_enabled
            or not all(self.credentials(provider))
        ):
            return (
                "The Aedrova owner must configure this provider’s OAuth app first. "
                "Your Bud can be saved while account sign-in is set up."
            )
        return ""

    def available(self, provider):
        return not self.setup_hint(provider)

    def redirect(self, provider):
        return self.config.origin.rstrip("/") + "/buds/oauth/" + provider + "/callback"

    def start(self, session, workspace, bud, provider, resource, hours):
        """Authorize a provider for the workspace; ``bud`` only decides where the desktop
        returns afterwards."""
        provider = connection_provider(provider)  # Docs, Slides and Sheets share one sign-in
        meta = META.get(provider)
        if meta is not None and meta.kind == "api_key":
            raise Denied(
                CATALOG[provider][0] + " connects with your own API key, not account sign-in."
            )
        if meta is not None and meta.kind == "browser":
            raise Denied(CATALOG[provider][0] + " opens in your browser. It needs no sign-in.")
        if bud is not None:
            dot, user = self.dots.dot(session, workspace, bud, guests=False)
            workspace = dot["workspace_id"]
        else:
            dot = None
            workspace, user = self.connections.member(session, workspace)
        hint = self.setup_hint(provider)
        if hint:
            raise Denied(hint)
        resource = "" if not resource.strip() else validate_resource(provider, resource)
        if not 1 <= hours <= 2160:
            raise Denied("Choose an access lifetime from 1 hour to 90 days.")
        state = secrets.token_urlsafe(32)
        payload = dict(
            dot=dot,
            workspace=workspace,
            user=user,
            session=session,
            provider=provider,
            resource=resource,
            hours=hours,
            verifier=secrets.token_urlsafe(48),
            proof=secrets.token_urlsafe(32),
        )
        with self.store.tx() as db:
            db.execute(text("DELETE FROM bud_oauth WHERE expires<:t"), {"t": int(time.time())})
            db.execute(
                text("INSERT INTO bud_oauth(id,payload,expires) VALUES(:i,:p,:e)"),
                dict(
                    i=state_key(state),
                    p=self.store.cipher.encrypt(json.dumps(payload).encode()).decode(),
                    e=int(time.time()) + 600,
                ),
            )
        self.connections.audit(workspace, user, "connector_oauth_started:" + provider, dot)
        return {"url": self.config.origin + "/buds/authorize/" + state, "state": state}

    def state(self, state, *, transition=None):
        key = state_key(state)
        with self.store.tx() as db:
            row = (
                db.execute(
                    text("SELECT * FROM bud_oauth WHERE id=:i AND expires>:t"),
                    dict(i=key, t=int(time.time())),
                )
                .mappings()
                .first()
            )
            if not row:
                raise Denied("Authorization expired. Connect your tool again.")
            if transition:
                before, after = transition
                result = db.execute(
                    text("UPDATE bud_oauth SET status=:a WHERE id=:i AND status=:b"),
                    dict(a=after, i=key, b=before),
                )
                if result.rowcount != 1:
                    raise Denied("Authorization already used. Connect your tool again.")
        return dict(row), json.loads(self.store.cipher.decrypt(row["payload"].encode()))

    def fresh(self, payload):
        """The member who started the flow must still belong to the workspace."""
        _, user = self.connections.member(payload["session"], workspace_of(payload))
        if user != payload["user"]:
            raise Denied("Your workspace membership changed. Connect your tool again.")
        return user

    def authorize(self, state, browser_user):
        row, payload = self.state(state)
        if row["status"] != "pending":
            raise Denied("Authorization already opened. Connect your tool again.")
        if not hmac.compare_digest(browser_user, payload["user"]):
            raise Denied("Use the same Google account on the website and desktop app.")
        self.fresh(payload)
        if not self.available(payload["provider"]):
            raise Denied("Provider setup is no longer available.")
        provider = payload["provider"]
        if is_mcp(provider):
            return self.authorize_mcp(state, payload), payload
        self.state(state, transition=("pending", "opened"))
        if provider == "buffer":
            return BufferAdapter.connect_provider(
                self.credentials(provider)[0], self.redirect(provider), state, payload["verifier"]
            ), payload
        target, _, _ = PROVIDERS[provider]
        scope = requested(self.config, provider)
        params = dict(
            client_id=self.credentials(provider)[0],
            redirect_uri=self.redirect(provider),
            response_type="code",
            state=state,
        )
        if provider == "vercel":
            return (
                "https://vercel.com/integrations/"
                + self.config.vercel_bud_slug
                + "/new?"
                + urlencode({"state": state}),
                payload,
            )
        if provider == "stripe":
            from urllib.parse import parse_qsl, urlsplit, urlunsplit

            parts = urlsplit(self.config.stripe_bud_authorize_url)
            params = {**dict(parse_qsl(parts.query)), **params}
            target = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        if scope:
            params["scope"] = scope
        if provider not in {"notion", "stripe", "vercel"}:
            params.update(
                code_challenge=challenge(payload["verifier"]), code_challenge_method="S256"
            )
        if provider == "notion":
            params["owner"] = "user"
        if provider == "google":
            params.update(access_type="offline", prompt="consent")
        return target + "?" + urlencode(params), payload

    def save(self, state, payload):
        with self.store.tx() as db:
            db.execute(
                text("UPDATE bud_oauth SET payload=:p WHERE id=:i"),
                dict(
                    i=state_key(state),
                    p=self.store.cipher.encrypt(json.dumps(payload).encode()).decode(),
                ),
            )

    def authorize_mcp(self, state, payload):
        """Discover the vendor's sign-in, register Aedrova once, then send the member there.

        Discovery and registration happen before the link is spent, so a member can retry."""
        provider = payload["provider"]
        server = self.mcp.server(provider)
        client = self.mcp.registered_client(provider, server, self.redirect(provider))
        self.state(state, transition=("pending", "opened"))
        payload["issuer"] = server.issuer
        self.save(state, payload)
        params = dict(
            client_id=client.client_id,
            redirect_uri=self.redirect(provider),
            response_type="code",
            state=state,
            code_challenge=challenge(payload["verifier"]),
            code_challenge_method="S256",
            resource=endpoint(provider),  # RFC 8707, required by the MCP auth spec
        )
        if server.scopes:
            params["scope"] = " ".join(server.scopes)
        joiner = "&" if "?" in server.authorize else "?"
        return server.authorize + joiner + urlencode(params)

    def mcp_token(self, provider, issuer, *, code=None, verifier=None, refresh=None):
        """Exchange or refresh at the token endpoint the vendor's issuer names today.

        The client authenticates the way it registered. When the endpoint answers
        ``invalid_client`` the registration is forgotten: at once after a code exchange,
        and through ``InvalidClient.forget`` after a refresh, whose caller holds a row lock."""
        server = self.mcp.server(provider)
        if not issuer or server.issuer != issuer:
            raise Denied("Needs authorization")
        client = self.mcp.existing(provider, server, self.redirect(provider))
        if client is None:
            raise Denied("Needs authorization")
        if refresh:
            body = {"grant_type": "refresh_token", "refresh_token": refresh}
        else:
            body = {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect(provider),
                "code_verifier": verifier,
            }
        body["resource"] = endpoint(provider)
        kwargs = {}
        if client.method == "client_secret_basic" and client.secret:
            kwargs["auth"] = (client.client_id, client.secret)
        else:
            body["client_id"] = client.client_id
            if client.method == "client_secret_post" and client.secret:
                body["client_secret"] = client.secret
        try:
            result = self.token_response(server.token, provider, refresh, data=body, **kwargs)
            access, refresh_token, seconds = bearer(result, refresh, 3600)
        except InvalidClient:

            def forget():
                self.mcp.forget(provider, server, self.redirect(provider), client.client_id)

            if not refresh:
                forget()
            raise InvalidClient(forget) from None
        except Denied:
            raise
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            raise Denied("Authorization provider unavailable. Retry shortly.") from None
        return {
            "kind": "mcp",
            "access": access,
            "refresh": refresh_token,
            "token_expires": int(time.time()) + seconds,
            "issuer": issuer,
        }

    def mcp_choices(self, provider, access):
        """The resources a pinned MCP provider's sign-in may pick, for the picker only."""
        from aedrova_site.bud_tools.mcp import supabase

        if provider != supabase.PROVIDER:
            raise Denied("Choose a supported tool and resource.")
        return supabase.projects(access, self.client)

    def token_response(self, token_url, provider, refresh, **kwargs):
        """POST to a token endpoint and return its JSON object, failing closed."""
        headers = {"Accept": "application/json"}
        with self.client.stream("POST", token_url, headers=headers, **kwargs) as response:
            if response.status_code == 429:
                raise Denied("Authorization provider rate limit reached. Try again later.")
            refused = response.status_code in {400, 401, 403} or (
                provider == "supabase" and refresh and response.status_code == 404
            )
            if not refused:
                response.raise_for_status()
            raw = bytearray()
            for block in response.iter_bytes():
                raw.extend(block)
                if len(raw) > 32768:
                    if refused:
                        raise Denied("Needs authorization")
                    raise Denied("Unsupported authorization response.")
            try:
                result = json.loads(raw)
            except ValueError:
                if refused:
                    raise Denied("Needs authorization") from None
                raise
        if isinstance(result, dict) and result.get("error") == "invalid_client":
            raise InvalidClient(None)
        if refused:
            raise Denied("Needs authorization")
        if not isinstance(result, dict):
            raise Denied("Unsupported authorization response.")
        if result.get("error"):
            raise Denied("Needs authorization")
        return result

    def token(self, provider, *, code=None, verifier=None, refresh=None, issuer=None):
        if is_mcp(provider):
            return self.mcp_token(provider, issuer, code=code, verifier=verifier, refresh=refresh)
        if provider == "buffer":
            adapter = BufferAdapter(transport=self.transport)
            try:
                return adapter.token(
                    *self.credentials(provider),
                    self.redirect(provider),
                    code=code,
                    verifier=verifier,
                    refresh=refresh,
                )
            finally:
                adapter.close()
        if provider in {"stripe", "vercel"}:
            from aedrova_site.bud_account_oauth import exchange

            return exchange(self, provider, code=code, refresh=refresh)
        client_id, client_secret = self.credentials(provider)
        if not client_id or not client_secret:
            raise Denied("Needs authorization")
        body = {"grant_type": "refresh_token" if refresh else "authorization_code"}
        if refresh:
            body["refresh_token"] = refresh
        else:
            body.update(code=code, redirect_uri=self.redirect(provider))
            if provider not in {"notion", "stripe", "vercel"}:
                body["code_verifier"] = verifier
        token_url = PROVIDERS[provider][1]
        if provider == "figma" and refresh:
            token_url = "https://api.figma.com/v1/oauth/refresh"
            body = {"refresh_token": refresh}
        kwargs = {"auth": (client_id, client_secret)}
        if provider == "github":
            body.update(client_id=client_id, client_secret=client_secret)
            kwargs = {}
        if provider == "notion":
            kwargs["json"] = body
        else:
            kwargs["data"] = body
        try:
            result = self.token_response(token_url, provider, refresh, **kwargs)
            access, refresh_token, seconds = bearer(
                result, refresh, 28800 if provider == "github" else 3600
            )
            scope = result.get("scope")
            if provider == "google":
                granted = set(scope.split()) if isinstance(scope, str) else set()
                if refresh and not granted:  # a refresh may leave the scope out
                    granted = set(REQUESTED["google"].split()) - {"email"}
                if not granted <= GOOGLE_SCOPES:
                    raise Denied(
                        "This OAuth app requests excessive permissions. Ask the owner "
                        "to configure only the scopes Aedrova requests."
                    )
                if "https://www.googleapis.com/auth/drive.file" not in granted:
                    raise Denied(
                        "Allow Aedrova to use the files you pick, then connect Google again."
                    )
                token = {
                    "actor": "",
                    "kind": "oauth",
                    "access": access,
                    "refresh": refresh_token,
                    "token_expires": int(time.time()) + seconds,
                    "scopes": sorted(granted),
                }
                if not refresh:
                    token["email"] = google_email(self.config, result.get("id_token"))
                return token
            if scope and provider == "figma":
                scopes = set(scope.replace(",", " ").split() if isinstance(scope, str) else scope)
                # Reading the design, plus posting and reading back Bud comments.
                allowed = {"file_content:read", "file_comments:read", "file_comments:write"}
                if not scopes <= allowed:
                    raise Denied(
                        "This OAuth app requests excessive permissions. Ask the owner "
                        "to configure only the scopes Aedrova requests."
                    )
            granted = set(
                scope.replace(",", " ").split()
                if isinstance(scope, str)
                else map(str, scope if isinstance(scope, list) else ())
            )
            if provider == "figma" and scope is None:
                # Figma's token response omits the scope; the consent covered what was requested.
                granted = set(requested(self.config, "figma").split(","))
            granted.discard(WRITE_SCOPE)  # only Aedrova's own configuration may grant it
            if WRITE_SCOPE in grantable_scopes(self.config, provider):
                granted.add(WRITE_SCOPE)
            return {
                "actor": "",
                "kind": "oauth",
                "access": access,
                "refresh": refresh_token,
                "token_expires": int(time.time()) + seconds,
                "scopes": sorted(granted),
            }
        except Denied:
            raise
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            raise Denied("Authorization provider unavailable. Retry shortly.") from None

    def callback(self, provider, state, proof, code, *, denied=False):
        row, payload = self.state(state)
        if row["status"] != "opened":
            raise Denied("Authorization already used. Connect your tool again.")
        if payload["provider"] != provider or not hmac.compare_digest(payload["proof"], proof):
            raise Denied("Authorization browser changed. Connect your tool again.")
        self.state(state, transition=("opened", "processing"))
        connection_id, status = "", "failed"
        try:
            self.fresh(payload)
            if denied:
                raise Denied("Authorization was cancelled. Your account was not connected.")
            if not code or len(code) > 2000:
                raise Denied("Missing authorization code. Connect your tool again.")
            token = self.token(
                provider, code=code, verifier=payload["verifier"], issuer=payload.get("issuer")
            )
            resource = payload["resource"]
            if is_mcp(provider) and provider not in MCP_PINNED:
                resource = MCP_RESOURCE  # the vendor account; no picker
            if provider in MCP_PINNED:
                # The member picks one project from the account they signed in to; a project
                # chosen beforehand is kept only if the account has it.
                payload["choices"] = self.mcp_choices(provider, token["access"])
                if resource not in {choice["id"] for choice in payload["choices"]}:
                    resource = ""
            if provider == "google":
                resource = token["email"]  # the Google account; no picker
            if provider == "stripe":
                if resource and resource != token["actor"]:
                    raise Denied("The provider authorized a different account.")
                resource = token["actor"]
            if not resource:
                payload["token"] = token
                if provider not in MCP_PINNED:
                    payload["choices"] = resources(
                        provider,
                        token["access"],
                        self.transport,
                        **({"team": token.get("team", "")} if provider == "vercel" else {}),
                    )
                if provider == "vercel" and len(payload["choices"]) == 1:
                    resource = payload["choices"][0]["id"]
                else:
                    payload.pop("proof", None)
                    payload.pop("verifier", None)
                    status = "choose_resource"
                    return {"status": status}
            result = self.connections.connect_workspace(
                payload["session"],
                workspace_of(payload),
                provider,
                resource,
                token["access"],
                payload["hours"],
                oauth=token,
                dot=payload["dot"],
            )
            if provider == "google":
                # One Google connection per workspace: the newly connected account replaces
                # any earlier one.
                with self.store.tx() as db:
                    db.execute(
                        text(
                            "DELETE FROM workspace_connections WHERE workspace=:w "
                            "AND provider='google' AND id<>:i"
                        ),
                        {"w": workspace_of(payload), "i": result["id"]},
                    )
            connection_id, status = result["id"], "connected"
            return result
        finally:
            if status != "choose_resource":
                payload = {
                    **{k: payload[k] for k in ("dot", "user", "provider", "resource")},
                    "workspace": workspace_of(payload),
                }
            with self.store.tx() as db:
                db.execute(
                    text("UPDATE bud_oauth SET status=:s,connection_id=:c,payload=:p WHERE id=:i"),
                    dict(
                        s=status,
                        c=connection_id,
                        i=state_key(state),
                        p=self.store.cipher.encrypt(json.dumps(payload).encode()).decode(),
                    ),
                )

    def status(self, session, state):
        row, payload = self.state(state)
        workspace, user = self.connections.member(session, workspace_of(payload))
        if user != payload["user"]:
            raise Denied("This authorization is no longer available to your account.")
        status = row["status"]
        if status == "choose_resource":
            return {
                "status": status,
                "resources": payload["choices"],
                "requires_link": payload["provider"] not in PICKERS,
            }
        if status == "connected" and not any(
            grant["id"] == row["connection_id"] and grant["status"] == "Connected"
            for grant in self.connections.workspace.rows(workspace)
        ):
            status = "failed"
        return {
            "status": status,
            "connection": row["connection_id"] if status == "connected" else "",
        }

    def select(self, session, state, resource):
        row, payload = self.state(state)
        self.status(session, state)
        if row["status"] != "choose_resource":
            raise Denied("Connect your account again before selecting a resource.")
        resource = validate_resource(payload["provider"], resource)
        if payload["provider"] in PICKERS and resource not in {c["id"] for c in payload["choices"]}:
            raise Denied("Choose a resource from your authorized account.")
        self.state(state, transition=("choose_resource", "processing"))
        status, connection_id = "failed", ""
        try:
            self.fresh(payload)
            token = payload["token"]
            result = self.connections.connect_workspace(
                session,
                workspace_of(payload),
                payload["provider"],
                resource,
                token["access"],
                payload["hours"],
                oauth=token,
                dot=payload["dot"],
            )
            status, connection_id = "connected", result["id"]
            return result
        finally:
            payload["resource"] = resource
            payload = {
                **{k: payload[k] for k in ("dot", "user", "provider", "resource")},
                "workspace": workspace_of(payload),
            }
            with self.store.tx() as db:
                db.execute(
                    text("UPDATE bud_oauth SET status=:s,connection_id=:c,payload=:p WHERE id=:i"),
                    dict(
                        s=status,
                        c=connection_id,
                        i=state_key(state),
                        p=self.store.cipher.encrypt(json.dumps(payload).encode()).decode(),
                    ),
                )


class OAuthBody(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: UUID
    dot: UUID | None = None  # only decides where the desktop returns afterwards
    provider: str = Field(max_length=40)
    resource: str = Field(default="", max_length=200)
    hours: int = Field(default=24, ge=1, le=2160, strict=True)


class ResourceBody(BaseModel):
    model_config = {"extra": "forbid"}
    state: str = Field(min_length=40, max_length=100)
    resource: str = Field(min_length=1, max_length=200)


def install(app, connections, auth):
    oauth = BudOAuth(connections)
    connections.oauth = oauth

    @app.post("/api/buds/oauth/start")
    def start(request: Request, body: OAuthBody):
        session = auth(request, change=True)
        oauth.store.rate_limit(
            "bud-oauth:" + hashlib.sha256(session.encode()).hexdigest(), limit=10
        )
        return oauth.start(
            session,
            str(body.workspace),
            str(body.dot) if body.dot else None,
            body.provider,
            body.resource,
            body.hours,
        )

    @app.get("/api/buds/oauth/status")
    def status(request: Request, state: str):
        return oauth.status(auth(request), state)

    @app.post("/api/buds/oauth/select")
    def select(request: Request, body: ResourceBody):
        return oauth.select(auth(request, change=True), body.state, body.resource)

    @app.get("/buds/authorize/{state}")
    def authorize(request: Request, state: str):
        oauth.dots.enabled()
        try:
            oauth.state(state)
        except Denied:
            return TEMPLATES.TemplateResponse(
                request=request,
                name="bud-account-error.html",
                context={
                    "message": "This connection link has expired or was already used. "
                    "Return to your Bud and choose Connect your account for a fresh link.",
                    "expired": True,
                },
                status_code=403,
                headers={"X-Aedrova-Branded-Error": "1"},
            )
        try:
            user = oauth.dots.identity.user(auth(request))["id"]
        except Denied:
            return RedirectResponse("/auth/google?" + urlencode({"bud": state}), status_code=303)
        try:
            target, payload = oauth.authorize(state, user)
        except Denied as error:
            return TEMPLATES.TemplateResponse(
                request=request,
                name="bud-account-error.html",
                context={
                    "message": str(error),
                    "retry_url": "/auth/google?" + urlencode({"bud": state}),
                },
                status_code=403,
                headers={"X-Aedrova-Branded-Error": "1"},
            )
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            "aedrova_bud_" + state_key(state)[:16],
            payload["proof"],
            httponly=True,
            secure=oauth.config.origin.startswith("https://"),
            samesite="lax",
            max_age=600,
            path="/buds/oauth/" + payload["provider"],
        )
        return response

    @app.get("/buds/oauth/{provider}/callback")
    def callback(request: Request, provider: str, state: str = "", code: str = "", error: str = ""):
        oauth.dots.enabled()
        cookie = "aedrova_bud_" + state_key(state)[:16]
        try:
            result = oauth.callback(
                provider, state, request.cookies.get(cookie, ""), code, denied=bool(error)
            )
        except Denied:
            row, payload = oauth.state(state)
            if not error or row["status"] != "failed" or payload["provider"] != provider:
                raise
            response = TEMPLATES.TemplateResponse(
                request=request,
                name="bud-account-error.html",
                context={"cancelled": True},
            )
            response.delete_cookie(cookie, path="/buds/oauth/" + provider)
            return response
        _, payload = oauth.state(state)
        response = confirmation(
            request, provider, payload["dot"], selecting=result.get("status") == "choose_resource"
        )
        response.delete_cookie(cookie, path="/buds/oauth/" + provider)
        return response
