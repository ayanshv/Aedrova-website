"""Sign-in for hosted MCP servers: OAuth 2.1 discovery and dynamic client registration.

The MCP endpoint names its authorization server in protected-resource metadata (RFC 9728);
that server's metadata (RFC 8414) gives the authorize, token and registration endpoints.
Aedrova registers itself once per provider, issuer and callback (RFC 7591) and keeps the
client in ``mcp_clients`` with its secret encrypted. When a server offers no registration,
the owner may configure ``AEDROVA_<PROVIDER>_CLIENT_ID`` and ``_CLIENT_SECRET`` instead.

A provider with a pinned issuer refuses any other authorization server before fetching its
metadata. A registered client keeps the token-endpoint auth method the server answered and
when its secret expires; an expired client, or one the token endpoint calls
``invalid_client``, is forgotten so the next sign-in registers Aedrova again, once.

Only https URLs are fetched, redirects are not followed and responses are size-capped.
Tokens, codes, verifiers and client secrets never appear in logs or error text.
"""

import json
import os
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from sqlalchemy import inspect, text

from aedrova_site.store import Denied

# The hosted MCP endpoint each ``mcp`` provider signs in to. One source for every caller.
# It is also the OAuth ``resource`` (RFC 8707). Supabase adds the connection's project to
# this base per call (``supabase.endpoint``); its protected-resource document names the base.
MCP_ENDPOINTS: dict[str, str] = {
    "linear": "https://mcp.linear.app/mcp",
    "supabase": "https://mcp.supabase.com/mcp",
}
# The authorization server each provider's endpoint must name; anything else is refused
# before its metadata is fetched. From the vendor's published OAuth metadata.
MCP_ISSUERS: dict[str, str] = {
    "linear": "https://mcp.linear.app",
    # https://mcp.supabase.com/.well-known/oauth-protected-resource/mcp names this server,
    # and its RFC 8414 metadata gives this issuer (checked 2026-12-10).
    "supabase": "https://api.supabase.com",
}
assert set(MCP_ISSUERS) == set(MCP_ENDPOINTS), "Every MCP endpoint needs a pinned issuer"
LIMIT = 64 * 1024
SCHEMA = """CREATE TABLE IF NOT EXISTS mcp_clients (
 provider TEXT NOT NULL, issuer TEXT NOT NULL, redirect_uri TEXT NOT NULL,
 client_id TEXT NOT NULL, client_secret TEXT,
 auth_method TEXT NOT NULL DEFAULT 'client_secret_basic',
 secret_expires BIGINT NOT NULL DEFAULT 0,
 PRIMARY KEY(provider, issuer, redirect_uri))"""
METHODS = frozenset({"client_secret_basic", "client_secret_post", "none"})
# A client whose secret expires within this many seconds is treated as already expired.
EXPIRY_MARGIN = 60
UNAVAILABLE = "The tool's sign-in service is unavailable. Retry shortly."
UNSUPPORTED = "The tool's sign-in service is not set up in a way Aedrova can use."


@dataclass(frozen=True)
class AuthServer:
    issuer: str
    authorize: str
    token: str
    register: str | None
    scopes: tuple[str, ...] = ()
    auth_methods: tuple[str, ...] = ()


@dataclass(frozen=True)
class Registered:
    """The client Aedrova signs in with at one authorization server."""

    client_id: str
    secret: str | None
    method: str  # token-endpoint auth: client_secret_basic, client_secret_post or none
    expires: int = 0  # when the secret expires (Unix seconds); 0 never

    @property
    def expired(self):
        return bool(self.expires) and self.expires <= int(time.time()) + EXPIRY_MARGIN


class InvalidClient(Denied):
    """The token endpoint no longer knows Aedrova's client.

    ``forget`` drops that registration; a caller holding a database lock calls it after
    releasing the lock."""

    def __init__(self, forget):
        super().__init__("Needs authorization")
        self.forget = forget


def endpoint(provider):
    try:
        return MCP_ENDPOINTS[provider]
    except KeyError:
        raise Denied("Choose a supported tool and resource.") from None


def secure(url):
    """An absolute https URL with a host and no fragment or credentials, else None."""
    if not isinstance(url, str) or len(url) > 2000:
        return None
    parts = urlsplit(url)
    if parts.scheme != "https" or not parts.hostname or parts.fragment or "@" in parts.netloc:
        return None
    return url


def well_known(base, name):
    """RFC 8414 / RFC 9728: the well-known segment goes between the host and the path."""
    parts = urlsplit(base)
    path = parts.path.rstrip("/")
    return "https://" + parts.netloc + "/.well-known/" + name + path


def fetch(client, url):
    """GET JSON metadata; None when the document does not exist."""
    try:
        with client.stream("GET", url, headers={"Accept": "application/json"}) as response:
            if response.status_code == 404:
                return None
            if response.status_code != 200:
                raise Denied(UNAVAILABLE)
            raw = bytearray()
            for block in response.iter_bytes():
                raw.extend(block)
                if len(raw) > LIMIT:
                    raise Denied(UNSUPPORTED)
        document = json.loads(raw)
    except Denied:
        raise
    except (httpx.HTTPError, ValueError):
        raise Denied(UNAVAILABLE) from None
    if not isinstance(document, dict):
        raise Denied(UNSUPPORTED)
    return document


def discover(endpoint: str, client, *, issuer: str | None = None) -> AuthServer:
    """Find the authorization server for an MCP endpoint and check its metadata.

    ``issuer``, when given, is the only authorization server accepted."""
    if not secure(endpoint):
        raise Denied(UNSUPPORTED)
    canonical = endpoint.rstrip("/")
    origin = "https://" + urlsplit(endpoint).netloc
    resource = fetch(client, well_known(endpoint, "oauth-protected-resource"))
    expected = canonical
    if resource is None and canonical != origin:
        resource, expected = fetch(client, origin + "/.well-known/oauth-protected-resource"), origin
    if not resource:
        raise Denied(UNSUPPORTED)
    named = resource.get("resource")
    if named is not None and (not isinstance(named, str) or named.rstrip("/") != expected):
        raise Denied(UNSUPPORTED)
    servers = resource.get("authorization_servers")
    if not isinstance(servers, list) or not servers or not secure(servers[0]):
        raise Denied(UNSUPPORTED)
    if issuer is not None and servers[0] != issuer:
        raise Denied(UNSUPPORTED)
    issuer = servers[0]
    metadata = fetch(client, well_known(issuer, "oauth-authorization-server"))
    # RFC 8414 section 3.3: the issuer must be identical to the one the metadata was fetched for.
    if not metadata or metadata.get("issuer") != issuer:
        raise Denied(UNSUPPORTED)
    authorize = secure(metadata.get("authorization_endpoint"))
    token = secure(metadata.get("token_endpoint"))
    register = metadata.get("registration_endpoint")
    if not authorize or not token or (register is not None and not secure(register)):
        raise Denied(UNSUPPORTED)
    methods = metadata.get("code_challenge_methods_supported")
    if not isinstance(methods, list) or "S256" not in methods:
        raise Denied(UNSUPPORTED)  # the MCP auth spec requires PKCE S256
    responses = metadata.get("response_types_supported")
    if isinstance(responses, list) and "code" not in responses:
        raise Denied(UNSUPPORTED)
    return AuthServer(
        issuer=issuer,
        authorize=authorize,
        token=token,
        register=register,
        scopes=strings(resource.get("scopes_supported")),
        auth_methods=strings(metadata.get("token_endpoint_auth_methods_supported")),
    )


def strings(value):
    if not isinstance(value, list):
        return ()
    return tuple(
        item for item in value[:20] if isinstance(item, str) and item and item.isprintable()
    )


def configured(provider):
    """The owner-registered client for a provider, from ``AEDROVA_<P>_CLIENT_ID/SECRET``."""
    prefix = "AEDROVA_" + provider.upper()
    return (
        os.environ.get(prefix + "_CLIENT_ID", ""),
        os.environ.get(prefix + "_CLIENT_SECRET", "") or None,
    )


class McpAuth:
    def __init__(self, store, client):
        self.store, self.client = store, client
        with store.tx() as db:
            db.execute(text(SCHEMA))
            columns = {column["name"] for column in inspect(db).get_columns("mcp_clients")}
            if "auth_method" not in columns:
                db.execute(
                    text(
                        "ALTER TABLE mcp_clients ADD COLUMN auth_method TEXT NOT NULL "
                        "DEFAULT 'client_secret_basic'"
                    )
                )
            if "secret_expires" not in columns:
                db.execute(
                    text(
                        "ALTER TABLE mcp_clients ADD COLUMN secret_expires BIGINT NOT NULL "
                        "DEFAULT 0"
                    )
                )

    def server(self, provider):
        """The checked authorization server for a provider's endpoint and pinned issuer."""
        return discover(endpoint(provider), self.client, issuer=MCP_ISSUERS.get(provider))

    def registered_client(self, provider: str, server: AuthServer, redirect_uri: str) -> Registered:
        """The client Aedrova signs in with, registering once if needed.

        An expired cached client is forgotten and registered again, once."""
        from aedrova_site.bud_providers import CATALOG

        key = {"p": provider, "i": server.issuer, "r": redirect_uri}
        cached = self.lookup(key)
        if cached and not cached.expired:
            return cached
        if cached:
            self.forget(provider, server, redirect_uri, cached.client_id)
        if not server.register:
            client = self.configured_client(provider)
            if client:
                return client
            name = CATALOG[provider][0] if provider in CATALOG else provider.title()
            raise Denied(name + " needs an app registration before it can connect.")
        method = "client_secret_basic"
        if server.auth_methods and method not in server.auth_methods:
            method = "none"
        body = {
            "client_name": "Aedrova",
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": method,
        }
        try:
            with self.client.stream(
                "POST", server.register, json=body, headers={"Accept": "application/json"}
            ) as response:
                if response.status_code not in {200, 201}:
                    raise Denied(UNAVAILABLE if response.status_code >= 500 else UNSUPPORTED)
                raw = bytearray()
                for block in response.iter_bytes():
                    raw.extend(block)
                    if len(raw) > LIMIT:
                        raise Denied(UNSUPPORTED)
            result = json.loads(raw)
        except Denied:
            raise
        except (httpx.HTTPError, ValueError):
            raise Denied(UNAVAILABLE) from None
        if not isinstance(result, dict):
            raise Denied(UNSUPPORTED)
        client_id, secret = result.get("client_id"), result.get("client_secret")
        if not isinstance(client_id, str) or not 1 <= len(client_id) <= 512:
            raise Denied(UNSUPPORTED)
        if secret is not None and (not isinstance(secret, str) or not 1 <= len(secret) <= 4096):
            raise Denied(UNSUPPORTED)
        answered = result.get("token_endpoint_auth_method", method)
        if answered not in METHODS or (answered != "none" and not secret):
            raise Denied(UNSUPPORTED)
        expires = result.get("client_secret_expires_at", 0)
        if type(expires) is not int or expires < 0:
            raise Denied(UNSUPPORTED)
        if Registered(client_id, secret, answered, expires).expired:
            raise Denied(UNSUPPORTED)  # registering again would only loop
        sealed = self.store.cipher.encrypt(secret.encode()).decode() if secret else None
        with self.store.tx() as db:
            # A concurrent registration may have won; keep the first so both flows agree.
            db.execute(
                text(
                    "INSERT INTO mcp_clients(provider,issuer,redirect_uri,client_id,"
                    "client_secret,auth_method,secret_expires) VALUES(:p,:i,:r,:c,:s,:m,:e) "
                    "ON CONFLICT(provider,issuer,redirect_uri) DO NOTHING"
                ),
                {**key, "c": client_id, "s": sealed, "m": answered, "e": expires},
            )
        return self.lookup(key)

    def existing(self, provider, server, redirect_uri):
        """The client a sign-in already used, without registering; None when there is none.

        Token requests use this: a newly registered client could not redeem an earlier
        client's code or refresh token, and it reads only, so it is safe under a row lock.
        An expired client reads as None; the member's next sign-in registers again."""
        cached = self.lookup({"p": provider, "i": server.issuer, "r": redirect_uri})
        if cached:
            return None if cached.expired else cached
        if not server.register:
            return self.configured_client(provider)
        return None

    @staticmethod
    def configured_client(provider):
        client_id, secret = configured(provider)
        if not client_id:
            return None
        return Registered(client_id, secret, "client_secret_basic" if secret else "none")

    def forget(self, provider, server, redirect_uri, client_id):
        """Drop a registration the server no longer honours; a newer one is kept."""
        with self.store.tx() as db:
            db.execute(
                text(
                    "DELETE FROM mcp_clients WHERE provider=:p AND issuer=:i "
                    "AND redirect_uri=:r AND client_id=:c"
                ),
                {"p": provider, "i": server.issuer, "r": redirect_uri, "c": client_id},
            )

    def lookup(self, key):
        """The cached client, or None. Reads only."""
        with self.store.tx(write=False) as db:
            row = (
                db.execute(
                    text(
                        "SELECT client_id,client_secret,auth_method,secret_expires "
                        "FROM mcp_clients WHERE provider=:p AND issuer=:i AND redirect_uri=:r"
                    ),
                    key,
                )
                .mappings()
                .first()
            )
        if not row:
            return None
        secret = row["client_secret"]
        return Registered(
            row["client_id"],
            self.store.cipher.decrypt(secret.encode()).decode() if secret else None,
            row["auth_method"] if row["auth_method"] in METHODS else "client_secret_basic",
            row["secret_expires"] or 0,
        )
