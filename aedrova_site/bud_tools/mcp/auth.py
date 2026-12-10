"""Sign-in for hosted MCP servers: OAuth 2.1 discovery and dynamic client registration.

The MCP endpoint names its authorization server in protected-resource metadata (RFC 9728);
that server's metadata (RFC 8414) gives the authorize, token and registration endpoints.
Aedrova registers itself once per provider, issuer and callback (RFC 7591) and keeps the
client in ``mcp_clients`` with its secret encrypted. When a server offers no registration,
the owner may configure ``AEDROVA_<PROVIDER>_CLIENT_ID`` and ``_CLIENT_SECRET`` instead.

Only https URLs are fetched, redirects are not followed and responses are size-capped.
Tokens, codes, verifiers and client secrets never appear in logs or error text.
"""

import json
import os
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx
from sqlalchemy import text

from aedrova_site.store import Denied

# The hosted MCP endpoint each ``mcp`` provider signs in to. One source for every caller.
MCP_ENDPOINTS: dict[str, str] = {}
LIMIT = 64 * 1024
SCHEMA = """CREATE TABLE IF NOT EXISTS mcp_clients (
 provider TEXT NOT NULL, issuer TEXT NOT NULL, redirect_uri TEXT NOT NULL,
 client_id TEXT NOT NULL, client_secret TEXT,
 PRIMARY KEY(provider, issuer, redirect_uri))"""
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


def discover(endpoint: str, client) -> AuthServer:
    """Find the authorization server for an MCP endpoint and check its metadata."""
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

    def discover(self, endpoint):
        return discover(endpoint, self.client)

    def registered_client(
        self, provider: str, server: AuthServer, redirect_uri: str
    ) -> tuple[str, str | None]:
        """The client id and secret Aedrova signs in with, registering once if needed."""
        from aedrova_site.bud_providers import CATALOG

        key = {"p": provider, "i": server.issuer, "r": redirect_uri}
        cached = self.lookup(key)
        if cached:
            return cached
        if not server.register:
            client_id, secret = configured(provider)
            if client_id:
                return client_id, secret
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
        sealed = self.store.cipher.encrypt(secret.encode()).decode() if secret else None
        with self.store.tx() as db:
            # A concurrent registration may have won; keep the first so both flows agree.
            db.execute(
                text(
                    "INSERT INTO mcp_clients(provider,issuer,redirect_uri,client_id,client_secret) "
                    "VALUES(:p,:i,:r,:c,:s) ON CONFLICT(provider,issuer,redirect_uri) DO NOTHING"
                ),
                {**key, "c": client_id, "s": sealed},
            )
        return self.lookup(key)

    def existing(self, provider, server, redirect_uri):
        """The client a sign-in already used, without registering; None when there is none.

        Token requests use this: a newly registered client could not redeem an earlier
        client's code or refresh token, and it reads only, so it is safe under a row lock."""
        cached = self.lookup({"p": provider, "i": server.issuer, "r": redirect_uri})
        if cached:
            return cached
        client_id, secret = configured(provider)
        if client_id and not server.register:
            return client_id, secret
        return None

    def lookup(self, key):
        with self.store.tx(write=False) as db:
            row = (
                db.execute(
                    text(
                        "SELECT client_id,client_secret FROM mcp_clients "
                        "WHERE provider=:p AND issuer=:i AND redirect_uri=:r"
                    ),
                    key,
                )
                .mappings()
                .first()
            )
        if not row:
            return None
        secret = row["client_secret"]
        return row["client_id"], (
            self.store.cipher.decrypt(secret.encode()).decode() if secret else None
        )
