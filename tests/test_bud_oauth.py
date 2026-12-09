"""OAuth exchange, isolation, expiry, rotation and real-read boundaries (mock HTTP)."""

import base64
import hashlib
import json
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_dots import system as dot_system  # noqa: F401

from aedrova_site.app import create_app
from aedrova_site.bud_connections import BudConnections
from aedrova_site.bud_oauth import PROVIDERS, BudOAuth, state_key
from aedrova_site.bud_providers import ReadProvider
from aedrova_site.config import Config
from aedrova_site.store import Denied


@pytest.fixture
def system(dot_system):  # noqa: F811
    dots, dot, user = dot_system
    for key in ("figma", "notion", "supabase"):
        setattr(dots.config, key + "_bud_client_id", "app-id")
        setattr(dots.config, key + "_bud_client_secret", "app-secret")
    connections = BudConnections(dots)
    seen = []

    def transport(request):
        seen.append(request)
        return httpx.Response(
            200,
            json=dict(
                access_token="oauth-access-private",
                token_type="bearer",
                refresh_token="oauth-refresh-private",
                expires_in=3600,
            ),
        )

    oauth = BudOAuth(connections, transport=httpx.MockTransport(transport))
    connections.oauth = oauth
    dots.connections = connections
    connections.providers["figma"].execute = MagicMock(
        return_value={"records": {"title": "Design"}}
    )
    yield oauth, dot, user, seen
    connections.close()


def started(system, provider="figma", resource="fileKey123"):
    oauth, dot, user, _ = system
    result = oauth.start("session", dot["workspace_id"], dot["id"], provider, resource, 24)
    target, payload = oauth.authorize(result["state"], user)
    return result["state"], payload, target


def complete(system):
    oauth, dot, _, _ = system
    state, payload, _ = started(system)
    result = oauth.callback("figma", state, payload["proof"], "authorization-code")
    return result, state


def test_real_read_required_encrypted_credentials_and_poll_bound_to_account(system):
    oauth, dot, user, _ = system
    result, state = complete(system)
    oauth.connections.providers["figma"].execute.assert_called_once_with(
        "oauth-access-private", "fileKey123", "design", oauth=True
    )
    assert oauth.status("session", state) == {"status": "connected", "connection": result["id"]}
    with oauth.store.tx() as db:
        raw = str(db.execute(text("SELECT secret FROM bud_connections")).all())
        raw += str(db.execute(text("SELECT payload FROM bud_oauth")).all())
        assert "oauth-access-private" not in raw and "oauth-refresh-private" not in raw
    listing = oauth.connections.listing(dot, user)
    assert "oauth-access-private" not in json.dumps(listing)
    _, payload = oauth.state(state)
    assert "session" not in payload and "proof" not in payload and "verifier" not in payload
    oauth.dots.identity.require.return_value = {"id": str(uuid4())}
    with pytest.raises(Denied):
        oauth.status("other-account", state)
    with pytest.raises(Denied):
        oauth.connections.execute(
            "other-account", dot["workspace_id"], dot["id"], result["id"] + ".design"
        )


@pytest.mark.parametrize(
    "provider,resource",
    [
        ("github", "owner/repo"),
        ("figma", "fileKey123"),
        ("notion", str(uuid4())),
        ("supabase", "a" * 20),
    ],
)
def test_fixed_endpoints_provider_scopes_pkce_and_confidential_exchange(system, provider, resource):
    oauth, _, _, seen = system
    if provider == "supabase":
        oauth.config.origin = "https://connections.example.test"
    state, payload, target = started(system, provider, resource)
    parsed = urlparse(target)
    assert parsed.hostname == urlparse(PROVIDERS[provider][0]).hostname
    params = parse_qs(parsed.query)
    assert params["state"] == [state] and params["redirect_uri"] == [oauth.redirect(provider)]
    if provider == "notion":
        assert "code_challenge" not in params and params["owner"] == ["user"]
    else:
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(payload["verifier"].encode()).digest())
            .decode()
            .rstrip("=")
        )
        assert params["code_challenge"] == [challenge]
    oauth.token(provider, code="code", verifier=payload["verifier"])
    request = seen[-1]
    assert str(request.url) == PROVIDERS[provider][1] and request.method == "POST"
    body = (
        json.loads(request.content)
        if provider == "notion"
        else {key: value[0] for key, value in parse_qs(request.content.decode()).items()}
    )
    assert body["grant_type"] == "authorization_code"
    assert body["redirect_uri"] == oauth.redirect(provider)
    if provider != "github":
        assert request.headers["authorization"].startswith("Basic ")
    if provider == "supabase":
        assert "scope" not in params


def test_wrong_browser_provider_replay_and_expiry_are_blocked(system):
    oauth, _, user, _ = system
    state, payload, _ = started(system)
    for provider, proof in (("notion", payload["proof"]), ("figma", "wrong-browser")):
        with pytest.raises(Denied, match="browser"):
            oauth.callback(provider, state, proof, "code")
    oauth.callback("figma", state, payload["proof"], "code")
    with pytest.raises(Denied):
        oauth.callback("figma", state, payload["proof"], "code")
    state, _, _ = started(system)
    with oauth.store.tx() as db:
        db.execute(text("UPDATE bud_oauth SET expires=0 WHERE id=:i"), {"i": state_key(state)})
    with pytest.raises(Denied, match="expired"):
        oauth.authorize(state, user)


def test_wrong_aedrova_account_never_opens_provider(system):
    oauth, dot, _, _ = system
    result = oauth.start("session", dot["workspace_id"], dot["id"], "figma", "fileKey123", 24)
    with pytest.raises(Denied, match="same Google"):
        oauth.authorize(result["state"], str(uuid4()))
    assert oauth.state(result["state"])[0]["status"] == "pending"


@pytest.mark.parametrize("cause", ["version", "cancel", "provider", "membership", "during-read"])
def test_failed_or_changed_authorization_never_creates_connection(system, cause):
    oauth, dot, _, _ = system
    state, payload, _ = started(system)
    if cause == "version":
        dot["version"] += 1
    if cause == "provider":
        oauth.connections.providers["figma"].execute.side_effect = Denied("Permission issue")
    if cause == "membership":
        oauth.dots.identity.require.side_effect = Denied("No membership")
    if cause == "during-read":

        def changed(*args, **kwargs):
            dot["version"] += 1
            return {"records": []}

        oauth.connections.providers["figma"].execute.side_effect = changed
    with pytest.raises(Denied):
        oauth.callback("figma", state, payload["proof"], "code", denied=cause == "cancel")
    with oauth.store.tx() as db:
        assert db.execute(text("SELECT count(*) FROM bud_connections")).scalar() == 0
    assert oauth.state(state)[0]["status"] == "failed"


def expire_access(oauth, connection):
    with oauth.store.tx() as db:
        encrypted = db.execute(
            text("SELECT secret FROM bud_connections WHERE id=:i"), {"i": connection}
        ).scalar()
        envelope = json.loads(oauth.store.cipher.decrypt(encrypted.encode()))
        envelope["token_expires"] = 1
        db.execute(
            text("UPDATE bud_connections SET secret=:s WHERE id=:i"),
            dict(
                i=connection, s=oauth.store.cipher.encrypt(json.dumps(envelope).encode()).decode()
            ),
        )


def test_refresh_rotates_tokens_without_extending_grant_or_resurrecting_disconnect(system):
    oauth, dot, user, seen = system
    result, _ = complete(system)
    before = oauth.connections.rows(dot, user)[0]
    expire_access(oauth, result["id"])
    evidence = oauth.connections.execute(
        "session", dot["workspace_id"], dot["id"], result["id"] + ".design"
    )
    assert evidence["records"]["title"] == "Design"
    assert seen[-1].url.path == "/v1/oauth/refresh"
    assert parse_qs(seen[-1].content.decode()) == {"refresh_token": ["oauth-refresh-private"]}
    after = oauth.connections.rows(dot, user)[0]
    assert before["expires"] == after["expires"] and before["id"] == after["id"]
    oauth.connections.disconnect("session", dot["workspace_id"], dot["id"], result["id"])
    with pytest.raises(Denied):
        oauth.connections.access(after, force=True)
    assert oauth.connections.rows(dot, user) == []


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401),
        httpx.Response(302, headers={"location": "https://evil.test"}),
        httpx.Response(200, json={"access_token": "bad token"}),
        httpx.Response(200, json={"access_token": "private-token", "expires_in": -1}),
        httpx.Response(200, json={"access_token": "private-token", "scope": "read write"}),
        httpx.Response(200, content=b"x" * 33000),
    ],
)
def test_bad_token_responses_fail_closed_without_leaking_secrets(system, response):
    oauth, _, _, _ = system
    oauth.client.close()
    oauth.client = httpx.Client(
        transport=httpx.MockTransport(lambda _: response), follow_redirects=False
    )
    with pytest.raises(Denied) as error:
        oauth.token("supabase", code="code", verifier="verifier")
    assert "private-token" not in str(error.value)


def test_refresh_token_is_withheld_if_provider_echoes_it(system):
    oauth, dot, _, _ = system
    result, _ = complete(system)
    oauth.connections.providers["figma"].execute.return_value = {"records": "oauth-refresh-private"}
    with pytest.raises(Denied, match="sensitive"):
        oauth.connections.execute(
            "session", dot["workspace_id"], dot["id"], result["id"] + ".design"
        )


@pytest.mark.parametrize("provider", ["figma"])
def test_oauth_reader_uses_bearer_instead_of_personal_token_headers(provider):
    def transport(request):
        assert request.headers["Authorization"] == "Bearer oauth-access-private"
        assert "X-Figma-Token" not in request.headers
        if provider == "figma":
            return httpx.Response(200, json={"name": "Design", "document": {"children": []}})
        return httpx.Response(
            200, json={"data": {"team": {"id": resource, "name": "Team", "key": "TEAM"}}}
        )

    resource = "fileKey123" if provider == "figma" else str(uuid4())
    tool = "design" if provider == "figma" else "team"
    reader = ReadProvider(provider, transport=httpx.MockTransport(transport))
    try:
        assert reader.execute("oauth-access-private", resource, tool, oauth=True)["records"]
    finally:
        reader.close()


def test_http_routes_google_handoff_cookie_proof_csrf_and_real_callback(tmp_path):
    config = Config(
        database=f"sqlite:///{tmp_path / 'http.db'}",
        encryption_key=Fernet.generate_key().decode(),
        dots_enabled=True,
        figma_bud_client_id="app",
        figma_bud_client_secret="secret",
    )
    app = create_app(config)
    dot = dict(
        id=str(uuid4()),
        workspace_id=str(uuid4()),
        provider="github",
        resource="owner/repo",
        version=1,
        name="Bud",
    )
    identity = app.state.identity
    identity.require = MagicMock(return_value={"id": "owner"})
    identity.request = MagicMock(return_value=[dot])
    identity.user = MagicMock(return_value={"id": "owner"})
    oauth = app.state.dots.connections.oauth
    oauth.client.close()
    oauth.client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(
                200, json=dict(access_token="private-oauth-access", expires_in=3600)
            )
        )
    )
    app.state.dots.connections.providers["figma"].execute = MagicMock(return_value={"records": []})
    body = dict(
        workspace=dot["workspace_id"], dot=dot["id"], provider="figma", resource="fileKey123"
    )
    with TestClient(app, base_url=config.origin) as client:
        assert client.post("/api/buds/oauth/start", json=body).status_code == 403
        app.state.store.session("cookie", {"access_token": "session", "csrf": "proof"})
        client.cookies.set("aedrova_session", "cookie")
        assert client.post("/api/buds/oauth/start", json=body).status_code == 403
        result = client.post(
            "/api/buds/oauth/start", json=body, headers={"x-csrf-token": "proof"}
        ).json()
        redirected = client.get(result["url"], follow_redirects=False)
        assert redirected.status_code == 303
        cookie = redirected.headers["set-cookie"]
        assert (
            "HttpOnly" in cookie and "SameSite=lax" in cookie and "Path=/buds/oauth/figma" in cookie
        )
        callback = client.get(
            "/buds/oauth/figma/callback", params={"state": result["state"], "code": "code"}
        )
        assert callback.status_code == 200 and "Figma is connected" in callback.text
        assert "private-oauth-access" not in callback.text
        assert "connected-bud look-builder" in callback.text
        assert "@Bud" in callback.text
        assert client.get("/static/bud-connected.css").status_code == 200
        assert client.get("/static/buds-atlas.png").status_code == 200
        assert (
            client.get("/api/buds/oauth/status", params={"state": result["state"]}).json()["status"]
            == "connected"
        )
        assert (
            client.get(
                "/buds/oauth/figma/callback", params={"state": result["state"], "code": "code"}
            ).status_code
            == 403
        )
        result = oauth.start("session", dot["workspace_id"], dot["id"], "figma", "fileKey123", 24)
        identity.user.return_value = {"id": "different-account"}
        mismatch = client.get(
            result["url"], follow_redirects=False, headers={"Accept": "text/html"}
        )
        assert mismatch.status_code == 403
        assert "text/html" in mismatch.headers["content-type"]
        assert "Use the same Google account" in mismatch.text
        assert "Choose Google account" in mismatch.text
        assert "x-aedrova-branded-error" not in mismatch.headers
        recovered = client.get("/buds/authorize/" + "x" * 50, headers={"Accept": "text/html"})
        assert recovered.status_code == 403
        assert "Start a new connection" in recovered.text
        assert "Connect your account for a fresh link" in recovered.text
        assert "Choose Google account" not in recovered.text
        assert "x-aedrova-branded-error" not in recovered.headers
        assert "Research Bud" in mismatch.text
        assert "private-oauth-access" not in mismatch.text
        identity.user.return_value = {"id": "owner"}
        cancelled = oauth.start(
            "session", dot["workspace_id"], dot["id"], "figma", "fileKey123", 24
        )
        client.get(cancelled["url"], follow_redirects=False)
        cancelled_page = client.get(
            "/buds/oauth/figma/callback",
            params={"state": cancelled["state"], "error": "access_denied"},
        )
        assert cancelled_page.status_code == 200
        assert "Connection cancelled. No new access was added." in cancelled_page.text
        assert "Choose Google account" not in cancelled_page.text
        assert oauth.status("session", cancelled["state"])["status"] == "failed"
        assert "Max-Age=0" in cancelled_page.headers["set-cookie"]
        client.cookies.clear()
        result = oauth.start("session", dot["workspace_id"], dot["id"], "figma", "fileKey123", 24)
        identity.user.side_effect = Denied("Sign in")
        redirect = client.get(result["url"], follow_redirects=False)
        assert redirect.status_code == 303 and redirect.headers["location"].startswith(
            "/auth/google?bud="
        )
        google = client.get(redirect.headers["location"], follow_redirects=False)
        assert google.status_code == 303
        saved = app.state.store.session(client.cookies.get("aedrova_oauth"))
        assert saved["bud"] == result["state"]
        identity.user.side_effect = None
        identity.request.return_value = {"access_token": "web-access"}
        redirect = client.get("/auth/callback?code=google-code", follow_redirects=False)
        assert redirect.headers["location"] == "/buds/authorize/" + result["state"]


def test_concurrent_refresh_uses_one_rotating_refresh_token(system):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    oauth, dot, user, seen = system
    result, _ = complete(system)
    expire_access(oauth, result["id"])
    grant = oauth.connections.rows(dot, user)[0]
    barrier = Barrier(4)

    def read(_):
        barrier.wait(timeout=5)
        return oauth.connections.access(dict(grant))[1]

    with ThreadPoolExecutor(max_workers=4) as pool:
        values = list(pool.map(read, range(4)))
    assert values == ["oauth-access-private"] * 4
    assert len(seen) == 2


def test_expired_grant_does_not_refresh_and_removal_during_read_withholds_evidence(system):
    oauth, dot, _, seen = system
    result, _ = complete(system)

    def removed(*args, **kwargs):
        oauth.connections.disconnect("session", dot["workspace_id"], dot["id"], result["id"])
        return {"records": []}

    oauth.connections.providers["figma"].execute.side_effect = removed
    with pytest.raises(Denied, match="disconnected"):
        oauth.connections.execute(
            "session", dot["workspace_id"], dot["id"], result["id"] + ".design"
        )
    oauth.connections.providers["figma"].execute.side_effect = None
    result, _ = complete(system)
    expire_access(oauth, result["id"])
    with oauth.store.tx() as db:
        db.execute(text("UPDATE bud_connections SET expires=0"))
    before = len(seen)
    with pytest.raises(Denied):
        oauth.connections.execute(
            "session", dot["workspace_id"], dot["id"], result["id"] + ".design"
        )
    assert len(seen) == before


@pytest.mark.parametrize("provider", ["figma", "notion", "supabase"])
def test_oauth_configuration_rejects_partial_credentials_and_hides_secrets(provider):
    with pytest.raises(ValueError, match="both"):
        Config(**{provider + "_bud_client_id": "app"}).validate()
    config = Config(
        **{provider + "_bud_client_id": "app", provider + "_bud_client_secret": "hidden-value"}
    )
    config.validate()
    assert "hidden-value" not in repr(config)


@pytest.mark.parametrize(
    "provider", list(__import__("aedrova_site.bud_providers", fromlist=["CATALOG"]).CATALOG)
)
def test_every_provider_uses_shared_confirmation_and_escapes_bud_name(provider):
    from starlette.requests import Request

    from aedrova_site.bud_providers import CATALOG
    from aedrova_site.connection_confirmation import COPY, confirmation

    request = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    response = confirmation(
        request,
        provider,
        {"name": "<script>bad</script>", "appearance": "finance", "color": "#55cca3"},
    )
    html = response.body.decode()
    assert CATALOG[provider][0] + " is connected</h1>" in html
    assert COPY[provider] in html
    assert "connected-bud look-finance" in html
    assert 'data-bud-color="#55CCA3"' in html
    assert "&lt;script&gt;bad&lt;/script&gt;" in html
    assert "<script>bad</script>" not in html


def test_supabase_http_callback_is_blocked_before_creating_authorization(system):
    oauth, dot, _, seen = system
    assert not oauth.available("supabase")
    with pytest.raises(Denied, match="HTTPS callback"):
        oauth.start("session", dot["workspace_id"], dot["id"], "supabase", "a" * 20, 24)
    with oauth.store.tx() as db:
        assert db.execute(text("SELECT count(*) FROM bud_oauth")).scalar() == 0
    assert not seen
    oauth.config.origin = "https://connections.example.test"
    assert oauth.available("supabase")
    assert oauth.redirect("supabase").startswith("https://")


def test_tiktok_oauth_uses_client_key_and_resolves_authorized_account(system):
    oauth, dot, user, _ = system
    oauth.config.origin = "https://connections.example.com"
    oauth.config.tiktok_bud_client_id = "tiktok-app"
    oauth.config.tiktok_bud_client_secret = "tiktok-secret"
    requests = []

    def exchange(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "access_token": "tiktok-access-private",
                "refresh_token": "tiktok-refresh-private",
                "expires_in": 86400,
                "token_type": "Bearer",
                "open_id": "account12345",
                "scope": "user.info.basic,video.list",
            },
        )

    oauth.client.close()
    oauth.client = httpx.Client(transport=httpx.MockTransport(exchange))
    oauth.connections.providers["tiktok"].execute = MagicMock(return_value={"records": {}})
    state, payload, target = started(system, "tiktok", "me")
    params = parse_qs(urlparse(target).query)
    assert params["client_key"] == ["tiktok-app"]
    assert "client_id" not in params
    assert params["scope"] == ["user.info.basic,video.list"]
    oauth.callback("tiktok", state, payload["proof"], "code")
    body = parse_qs(requests[0].content.decode())
    assert body["client_key"] == ["tiktok-app"]
    assert body["client_secret"] == ["tiktok-secret"]
    assert "authorization" not in requests[0].headers
    assert oauth.connections.providers["tiktok"].execute.call_args.args[1] == "account12345"


def test_tiktok_oauth_requires_https_and_rejects_broad_grants(system):
    oauth, _, _, _ = system
    oauth.config.tiktok_bud_client_id = "app"
    oauth.config.tiktok_bud_client_secret = "secret"
    oauth.config.origin = "http://localhost:8090"
    assert "HTTPS" in oauth.setup_hint("tiktok")
    oauth.client.close()
    oauth.client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "access_token": "private-token",
                    "open_id": "account12345",
                    "scope": "user.info.basic,video.list,video.publish",
                },
            )
        )
    )
    with pytest.raises(Denied, match="excessive permissions"):
        oauth.token("tiktok", code="code", verifier="verifier")


def test_sign_in_first_keeps_token_private_and_requires_verified_resource(system):
    oauth, dot, _, _ = system
    state, payload, _ = started(system, resource="")
    result = oauth.callback("figma", state, payload["proof"], "code")
    assert result == {"status": "choose_resource"}
    assert not oauth.connections.rows(dot, payload["user"])
    status = oauth.status("session", state)
    assert status == {"status": "choose_resource", "resources": [], "requires_link": True}
    assert "oauth-access-private" not in json.dumps(status)
    oauth.dots.identity.require.return_value = {"id": str(uuid4())}
    with pytest.raises(Denied):
        oauth.select("other-user", state, "fileKey123")
    oauth.dots.identity.require.return_value = {"id": payload["user"]}
    connection = oauth.select("session", state, "fileKey123")
    assert oauth.status("session", state)["connection"] == connection["id"]
    oauth.connections.providers["figma"].execute.assert_called_once()
    with pytest.raises(Denied):
        oauth.select("session", state, "fileKey123")
    _, stored = oauth.state(state)
    assert "token" not in stored and "session" not in stored


def test_discovered_resources_are_account_bound_and_not_arbitrary(system, monkeypatch):
    oauth, _, _, _ = system
    oauth.config.origin = "https://connections.example.test"
    monkeypatch.setattr(
        "aedrova_site.bud_oauth.resources", lambda *args: [{"id": "a" * 20, "name": "My app"}]
    )
    state, payload, _ = started(system, "supabase", "")
    oauth.callback("supabase", state, payload["proof"], "code")
    assert oauth.status("session", state)["resources"][0]["name"] == "My app"
    with pytest.raises(Denied, match="authorized account"):
        oauth.select("session", state, "b" * 20)
    assert oauth.state(state)[0]["status"] == "choose_resource"
    oauth.connections.providers["supabase"].execute = MagicMock(return_value={"records": {}})
    oauth.select("session", state, "a" * 20)
    oauth.connections.providers["supabase"].execute.assert_called_once_with(
        "oauth-access-private", "a" * 20, "project", oauth=True
    )


def test_deferred_selection_failure_scrubs_tokens_and_cannot_claim_success(system):
    oauth, _, _, _ = system
    state, payload, _ = started(system, resource="")
    oauth.callback("figma", state, payload["proof"], "code")
    oauth.connections.providers["figma"].execute.side_effect = Denied("Permission issue")
    with pytest.raises(Denied):
        oauth.select("session", state, "fileKey123")
    assert oauth.status("session", state)["status"] == "failed"
    assert "token" not in oauth.state(state)[1]


def test_figma_refresh_uses_documented_endpoint_basic_auth_and_keeps_refresh_token(system):
    oauth, _, _, _ = system
    seen = []

    def handler(request):
        seen.append(request)
        assert request.url == "https://api.figma.com/v1/oauth/refresh"
        assert request.headers["authorization"].startswith("Basic ")
        assert parse_qs(request.content.decode()) == {"refresh_token": ["original-refresh-private"]}
        return httpx.Response(
            200, json={"access_token": "renewed-access-private", "expires_in": 7776000}
        )

    oauth.client.close()
    oauth.client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    result = oauth.token("figma", refresh="original-refresh-private")
    assert result["access"] == "renewed-access-private"
    assert result["refresh"] == "original-refresh-private"
    assert len(seen) == 1


@pytest.mark.parametrize("provider", ["github", "tiktok"])
def test_revoked_refresh_returned_with_http_200_requires_reauthorization(system, provider):
    oauth, _, _, _ = system
    prefix = "github_dot" if provider == "github" else provider + "_bud"
    setattr(oauth.config, prefix + "_client_id", "client-id")
    setattr(oauth.config, prefix + "_client_secret", "client-secret")
    oauth.client.close()
    oauth.client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={"error": "invalid_grant", "error_description": "private-provider-details"},
            )
        )
    )
    with pytest.raises(Denied, match="^Needs authorization$"):
        oauth.token(provider, refresh="revoked-refresh-private")


def test_supabase_revoked_refresh_not_found_requires_reauthorization(system):
    oauth, _, _, _ = system
    oauth.config.supabase_bud_client_id = "client-id"
    oauth.config.supabase_bud_client_secret = "client-secret"
    oauth.client.close()
    oauth.client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(404, json={"message": "Token not found"})
        )
    )
    with pytest.raises(Denied, match="^Needs authorization$"):
        oauth.token("supabase", refresh="revoked-refresh-private")


def test_granted_scopes_are_saved_on_the_connection(system):
    oauth, dot, user, _ = system
    oauth.client.close()
    oauth.client = httpx.Client(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "access_token": "oauth-access-private",
                    "refresh_token": "oauth-refresh-private",
                    "token_type": "bearer",
                    "expires_in": 3600,
                    "scope": "file_content:read",
                },
            )
        )
    )
    complete(system)
    [row] = oauth.connections.rows(dot, user)
    assert row["scopes"] == "file_content:read"
    assert oauth.connections.listing(dot, user)[0]["actions"] == "none"
