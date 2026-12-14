"""Hosted MCP sign-in: discovery, dynamic registration, PKCE and refresh (mock HTTP)."""

import base64
import hashlib
import json
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import text
from test_dots import system as dot_system  # noqa: F401

from aedrova_site import bud_providers
from aedrova_site.bud_connections import BudConnections
from aedrova_site.bud_oauth import BudOAuth
from aedrova_site.bud_providers import Meta
from aedrova_site.bud_tools.mcp import auth
from aedrova_site.bud_tools.mcp.auth import AuthServer, discover
from aedrova_site.store import Denied

ENDPOINT = "https://mcp.acme.test/mcp"
ISSUER = "https://auth.acme.test"
PRM = {
    "resource": ENDPOINT,
    "authorization_servers": [ISSUER],
    "scopes_supported": ["read"],
}
ASM = {
    "issuer": ISSUER,
    "authorization_endpoint": ISSUER + "/authorize",
    "token_endpoint": ISSUER + "/token",
    "registration_endpoint": ISSUER + "/register",
    "code_challenge_methods_supported": ["S256"],
    "response_types_supported": ["code"],
    "token_endpoint_auth_methods_supported": ["client_secret_basic", "none"],
}


class Vendor:
    """A fake hosted MCP vendor: metadata, registration and token endpoints."""

    def __init__(self, prm=None, asm=None):
        self.prm = dict(PRM) if prm is None else prm
        self.asm = dict(ASM) if asm is None else asm
        self.seen = []
        self.token_status = 200
        self.token_error = "invalid_grant"
        self.registration = {}
        self.registered = 0

    def __call__(self, request):
        self.seen.append(request)
        path = request.url.path
        if request.url.host == "mcp.acme.test":
            if path == "/.well-known/oauth-protected-resource/mcp" and self.prm:
                return httpx.Response(200, json=self.prm)
            return httpx.Response(404)
        if path == "/.well-known/oauth-authorization-server" and self.asm:
            return httpx.Response(200, json=self.asm)
        if path == "/register":
            self.registered += 1
            client_id = "dyn-client" if self.registered == 1 else f"dyn-client-{self.registered}"
            return httpx.Response(
                201,
                json={
                    "client_id": client_id,
                    "client_secret": "dyn-client-secret",
                    **self.registration,
                },
            )
        if path == "/token":
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": self.token_error})
            return httpx.Response(
                200,
                json={
                    "access_token": "mcp-access-private",
                    "refresh_token": "mcp-refresh-private",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                },
            )
        return httpx.Response(404)

    def calls(self, path):
        return [r for r in self.seen if r.url.path == path]


@pytest.fixture
def vendor():
    return Vendor()


@pytest.fixture
def system(dot_system, vendor, monkeypatch):  # noqa: F811
    dots, dot, user = dot_system
    monkeypatch.setitem(
        bud_providers.CATALOG, "acme", ("Acme", "Product", "Acme issues", "Account", {})
    )
    monkeypatch.setitem(bud_providers.META, "acme", Meta("mcp", {"product": True}))
    monkeypatch.setitem(auth.MCP_ENDPOINTS, "acme", ENDPOINT)
    monkeypatch.setattr(dots.config, "acme_mcp", True, raising=False)
    connections = BudConnections(dots)
    oauth = BudOAuth(connections, transport=httpx.MockTransport(vendor))
    connections.oauth = oauth
    dots.connections = connections
    yield oauth, dot, user
    connections.close()


def authorized(system):
    oauth, dot, user = system
    started = oauth.start("session", dot["workspace_id"], None, "acme", "", 24)
    target, payload = oauth.authorize(started["state"], user)
    return started["state"], payload, target


def test_discovery_reads_protected_resource_then_authorization_server(vendor):
    with httpx.Client(transport=httpx.MockTransport(vendor)) as client:
        server = discover(ENDPOINT, client)
    assert server == AuthServer(
        issuer=ISSUER,
        authorize=ISSUER + "/authorize",
        token=ISSUER + "/token",
        register=ISSUER + "/register",
        scopes=("read",),
        auth_methods=("client_secret_basic", "none"),
    )
    assert [str(r.url) for r in vendor.seen] == [
        "https://mcp.acme.test/.well-known/oauth-protected-resource/mcp",
        "https://auth.acme.test/.well-known/oauth-authorization-server",
    ]


@pytest.mark.parametrize(
    "prm,asm",
    [
        ({**PRM, "authorization_servers": ["http://auth.acme.test"]}, ASM),
        (PRM, {**ASM, "issuer": "https://evil.test"}),
        (PRM, {**ASM, "token_endpoint": "http://auth.acme.test/token"}),
        (PRM, {**ASM, "code_challenge_methods_supported": ["plain"]}),
        ({**PRM, "resource": "https://other.test/mcp"}, ASM),
        ({}, ASM),
    ],
)
def test_discovery_refuses_insecure_or_mismatched_metadata(prm, asm):
    vendor = Vendor(prm, asm)
    with httpx.Client(transport=httpx.MockTransport(vendor)) as client:
        with pytest.raises(Denied):
            discover(ENDPOINT, client)


def test_discovery_refuses_http_endpoint(vendor):
    with httpx.Client(transport=httpx.MockTransport(vendor)) as client:
        with pytest.raises(Denied):
            discover("http://mcp.acme.test/mcp", client)
    assert vendor.seen == []


def test_authorize_uses_discovered_endpoint_registration_pkce_and_resource(system, vendor):
    oauth, _, _ = system
    state, payload, target = authorized(system)
    parsed = urlparse(target)
    assert parsed.scheme + "://" + parsed.netloc + parsed.path == ISSUER + "/authorize"
    params = parse_qs(parsed.query)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(payload["verifier"].encode()).digest())
        .decode()
        .rstrip("=")
    )
    assert params == {
        "client_id": ["dyn-client"],
        "redirect_uri": [oauth.redirect("acme")],
        "response_type": ["code"],
        "state": [state],
        "code_challenge": [challenge],
        "code_challenge_method": ["S256"],
        "resource": [ENDPOINT],
        "scope": ["read"],
    }
    registration = json.loads(vendor.calls("/register")[0].content)
    assert registration["redirect_uris"] == [oauth.redirect("acme")]
    assert registration["token_endpoint_auth_method"] == "client_secret_basic"
    assert oauth.state(state)[1]["issuer"] == ISSUER
    with oauth.store.tx() as db:
        row = db.execute(text("SELECT * FROM mcp_clients")).mappings().one()
    assert row["client_id"] == "dyn-client" and row["issuer"] == ISSUER
    assert "dyn-client-secret" not in row["client_secret"]
    assert oauth.store.cipher.decrypt(row["client_secret"].encode()) == b"dyn-client-secret"


def test_registration_is_cached_across_authorizations(system, vendor):
    authorized(system)
    authorized(system)
    assert len(vendor.calls("/register")) == 1


def test_no_registration_endpoint_and_no_configured_client_is_refused(system, vendor):
    oauth, dot, user = system
    vendor.asm.pop("registration_endpoint")
    started = oauth.start("session", dot["workspace_id"], None, "acme", "", 24)
    with pytest.raises(Denied, match=r"^Acme needs an app registration before it can connect\.$"):
        oauth.authorize(started["state"], user)
    # The link was not spent, so the member can retry once Aedrova is registered.
    assert oauth.state(started["state"])[0]["status"] == "pending"


def test_no_registration_endpoint_falls_back_to_configured_client(system, vendor, monkeypatch):
    oauth, _, _ = system
    vendor.asm.pop("registration_endpoint")
    monkeypatch.setenv("AEDROVA_ACME_CLIENT_ID", "owner-client")
    monkeypatch.setenv("AEDROVA_ACME_CLIENT_SECRET", "owner-secret")
    _, _, target = authorized(system)
    assert parse_qs(urlparse(target).query)["client_id"] == ["owner-client"]
    assert vendor.calls("/register") == []
    token = oauth.token("acme", code="the-code", verifier="v" * 43, issuer=ISSUER)
    exchange = vendor.calls("/token")[-1]
    expected = base64.b64encode(b"owner-client:owner-secret").decode()
    assert exchange.headers["authorization"] == "Basic " + expected
    assert token["access"] == "mcp-access-private"


def test_exchange_sends_pkce_verifier_resource_and_stores_mcp_envelope(system, vendor):
    oauth, _, _ = system
    _, payload, _ = authorized(system)
    token = oauth.token("acme", code="the-code", verifier=payload["verifier"], issuer=ISSUER)
    exchange = vendor.calls("/token")[-1]
    body = parse_qs(exchange.content.decode())
    assert body == {
        "grant_type": ["authorization_code"],
        "code": ["the-code"],
        "redirect_uri": [oauth.redirect("acme")],
        "code_verifier": [payload["verifier"]],
        "resource": [ENDPOINT],
    }
    expected = base64.b64encode(b"dyn-client:dyn-client-secret").decode()
    assert exchange.headers["authorization"] == "Basic " + expected
    assert set(token) == {"kind", "access", "refresh", "token_expires", "issuer"}
    assert token["kind"] == "mcp" and token["issuer"] == ISSUER
    assert token["refresh"] == "mcp-refresh-private"


def test_exchange_refuses_a_changed_issuer(system, vendor):
    oauth, _, _ = system
    authorized(system)
    with pytest.raises(Denied, match="Needs authorization"):
        oauth.token("acme", code="the-code", verifier="v" * 43, issuer="https://old.acme.test")
    assert vendor.calls("/token") == []


def mcp_grant(oauth, dot, user, *, expires_in=-10):
    envelope = {
        "kind": "mcp",
        "access": "mcp-access-old",
        "refresh": "mcp-refresh-old",
        "token_expires": int(time.time()) + expires_in,
        "issuer": ISSUER,
    }
    oauth.connections.workspace.upsert(
        dot["workspace_id"],
        "acme",
        "account",
        user,
        "mcp",
        oauth.store.cipher.encrypt(json.dumps(envelope).encode()).decode(),
        int(time.time()) + 86400,
        "",
    )
    return next(
        row for row in oauth.connections.workspace.rows(dot["workspace_id"]) if row["provider"]
    )


def test_expired_token_is_refreshed_once_under_the_row_lock(system, vendor):
    oauth, dot, user = system
    authorized(system)  # registers the client
    grant = mcp_grant(oauth, dot, user)
    grant, token, mode = oauth.connections.access(grant)
    assert token == "mcp-access-private" and mode is True
    refreshes = vendor.calls("/token")
    assert len(refreshes) == 1
    assert parse_qs(refreshes[0].content.decode()) == {
        "grant_type": ["refresh_token"],
        "refresh_token": ["mcp-refresh-old"],
        "resource": [ENDPOINT],
    }
    sealed = json.loads(oauth.store.cipher.decrypt(grant["secret"].encode()))
    assert sealed["kind"] == "mcp" and sealed["issuer"] == ISSUER
    assert sealed["refresh"] == "mcp-refresh-private"
    # The refreshed token is now current: no second refresh.
    assert oauth.connections.access(grant)[1] == "mcp-access-private"
    assert len(vendor.calls("/token")) == 1


def test_failed_refresh_needs_authorization_and_is_never_retried(system, vendor):
    oauth, dot, user = system
    authorized(system)
    vendor.token_status = 400
    grant = mcp_grant(oauth, dot, user)
    with pytest.raises(Denied, match="^Needs authorization$"):
        oauth.connections.access(grant)
    assert len(vendor.calls("/token")) == 1
    with oauth.store.tx() as db:
        status = db.execute(
            text("SELECT status FROM workspace_connections WHERE id=:i"), {"i": grant["id"]}
        ).scalar()
    assert status == "Needs authorization"
    with pytest.raises(Denied, match="^Needs authorization$"):
        oauth.connections.access(grant, force=True)
    assert len(vendor.calls("/token")) == 1


def test_tokens_codes_and_secrets_never_logged(system, vendor, caplog):
    oauth, dot, user = system
    caplog.set_level("DEBUG")
    _, payload, _ = authorized(system)
    oauth.token("acme", code="the-code", verifier=payload["verifier"], issuer=ISSUER)
    vendor.token_status = 400
    with pytest.raises(Denied):
        oauth.connections.access(mcp_grant(oauth, dot, user))
    for secret in (
        "mcp-access-private",
        "mcp-refresh-private",
        "mcp-refresh-old",
        "the-code",
        payload["verifier"],
        "dyn-client-secret",
    ):
        assert secret not in caplog.text


def client_row(oauth):
    with oauth.store.tx() as db:
        return db.execute(text("SELECT * FROM mcp_clients")).mappings().all()


def test_registration_stores_the_auth_method_and_secret_expiry(system, vendor):
    oauth, _, _ = system
    expires = int(time.time()) + 86400
    vendor.registration = {
        "token_endpoint_auth_method": "client_secret_post",
        "client_secret_expires_at": expires,
    }
    _, payload, _ = authorized(system)
    [row] = client_row(oauth)
    assert row["auth_method"] == "client_secret_post" and row["secret_expires"] == expires
    oauth.token("acme", code="the-code", verifier=payload["verifier"], issuer=ISSUER)
    exchange = vendor.calls("/token")[-1]
    assert "authorization" not in exchange.headers
    body = parse_qs(exchange.content.decode())
    assert body["client_id"] == ["dyn-client"]
    assert body["client_secret"] == ["dyn-client-secret"]


def test_registration_without_an_answered_method_keeps_the_requested_one(system, vendor):
    oauth, _, _ = system
    authorized(system)
    [row] = client_row(oauth)
    assert row["auth_method"] == "client_secret_basic" and row["secret_expires"] == 0


def test_public_client_sends_only_its_id(system, vendor):
    oauth, _, _ = system
    vendor.asm["token_endpoint_auth_methods_supported"] = ["none"]
    vendor.registration = {"client_secret": None, "token_endpoint_auth_method": "none"}
    _, payload, _ = authorized(system)
    oauth.token("acme", code="the-code", verifier=payload["verifier"], issuer=ISSUER)
    exchange = vendor.calls("/token")[-1]
    assert "authorization" not in exchange.headers
    body = parse_qs(exchange.content.decode())
    assert body["client_id"] == ["dyn-client"] and "client_secret" not in body


def expire_client(oauth):
    with oauth.store.tx() as db:
        db.execute(text("UPDATE mcp_clients SET secret_expires=:t"), {"t": int(time.time()) - 5})


def test_expired_client_is_registered_again_once(system, vendor):
    oauth, _, _ = system
    authorized(system)
    expire_client(oauth)
    _, _, target = authorized(system)
    assert parse_qs(urlparse(target).query)["client_id"] == ["dyn-client-2"]
    assert vendor.registered == 2
    [row] = client_row(oauth)
    assert row["client_id"] == "dyn-client-2"


def test_a_registration_that_is_already_expired_is_refused(system, vendor):
    oauth, dot, user = system
    vendor.registration = {"client_secret_expires_at": int(time.time()) - 5}
    started = oauth.start("session", dot["workspace_id"], None, "acme", "", 24)
    with pytest.raises(Denied):
        oauth.authorize(started["state"], user)
    assert vendor.registered == 1
    assert client_row(oauth) == []


def test_expired_client_at_token_time_needs_authorization(system, vendor):
    oauth, _, _ = system
    authorized(system)
    expire_client(oauth)
    with pytest.raises(Denied, match="^Needs authorization$"):
        oauth.token("acme", code="the-code", verifier="v" * 43, issuer=ISSUER)
    assert vendor.calls("/token") == []
    authorized(system)  # the next sign-in replaces the expired client, once
    assert vendor.registered == 2
    [row] = client_row(oauth)
    assert row["client_id"] == "dyn-client-2"


@pytest.mark.parametrize("status", [400, 401])
def test_invalid_client_forgets_the_registration(system, vendor, status):
    oauth, _, _ = system
    authorized(system)
    vendor.token_status, vendor.token_error = status, "invalid_client"
    with pytest.raises(Denied, match="^Needs authorization$"):
        oauth.token("acme", code="the-code", verifier="v" * 43, issuer=ISSUER)
    assert client_row(oauth) == []
    authorized(system)  # the next sign-in registers Aedrova again, once
    assert vendor.registered == 2


def test_invalid_grant_keeps_the_registration(system, vendor):
    oauth, _, _ = system
    authorized(system)
    vendor.token_status = 400
    with pytest.raises(Denied, match="^Needs authorization$"):
        oauth.token("acme", code="the-code", verifier="v" * 43, issuer=ISSUER)
    assert len(client_row(oauth)) == 1


def test_pinned_issuer_refuses_another_authorization_server(system, vendor, monkeypatch):
    oauth, dot, user = system
    monkeypatch.setitem(auth.MCP_ISSUERS, "acme", "https://auth.other.test")
    started = oauth.start("session", dot["workspace_id"], None, "acme", "", 24)
    with pytest.raises(Denied):
        oauth.authorize(started["state"], user)
    assert vendor.calls("/.well-known/oauth-authorization-server") == []
    assert vendor.calls("/register") == []


def test_invalid_client_on_refresh_forgets_the_registration_after_the_lock(system, vendor):
    oauth, dot, user = system
    authorized(system)
    vendor.token_status, vendor.token_error = 401, "invalid_client"
    grant = mcp_grant(oauth, dot, user)
    with pytest.raises(Denied, match="^Needs authorization$"):
        oauth.connections.access(grant)
    assert client_row(oauth) == []
    with oauth.store.tx() as db:
        status = db.execute(
            text("SELECT status FROM workspace_connections WHERE id=:i"), {"i": grant["id"]}
        ).scalar()
    assert status == "Needs authorization"


def test_every_mcp_endpoint_has_a_pinned_issuer_and_no_unpinned_discovery():
    from aedrova_site.bud_tools.mcp import auth as mcp_auth

    assert set(mcp_auth.MCP_ISSUERS) == set(mcp_auth.MCP_ENDPOINTS)
    assert "set(MCP_ISSUERS) == set(MCP_ENDPOINTS)" in Path(mcp_auth.__file__).read_text()
    assert not hasattr(mcp_auth.McpAuth, "discover")  # discovery always pins the issuer
