from dataclasses import replace
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi.testclient import TestClient

from aedrova_site.app import create_app
from aedrova_site.config import Config
from aedrova_site.store import Denied

ORIGIN = "https://aedrova.test"
CSRF = "__Host-aedrova_email_csrf"
EMAIL = "maya@example.test"
PASSWORD = "sample-password"
HASH = "token-hash-used-only-in-tests"


@pytest.fixture
def make_app(tmp_path):
    def create(**settings):
        return create_app(
            replace(
                Config(
                    database=f"sqlite:///{tmp_path / 'auth.sqlite'}",
                    origin=ORIGIN,
                    email_auth_enabled=True,
                ),
                **settings,
            )
        )

    return create


def submit(client, route, **data):
    if not client.cookies.get(CSRF):
        client.get("/signin")
    return client.post(
        route, data={"csrf": client.cookies.get(CSRF), **data}, follow_redirects=False
    )


def mock_session(monkeypatch, app, *, error=None):
    calls = []

    def identity(path, token="", *, method="GET", data=None):
        calls.append((path, token, method, data))
        if path == "/auth/v1/user":
            return {"id": "user-id"}
        if error:
            raise error
        return {"access_token": "private-access", "refresh_token": "private-refresh"}

    monkeypatch.setattr(app.state.identity, "request", identity)
    return calls


@pytest.mark.parametrize("remember", [False, True])
def test_sign_in_keeps_plan_and_session_lifetime(make_app, monkeypatch, remember):
    app = make_app()
    calls = mock_session(monkeypatch, app)
    original = app.state.store.session
    writes = []

    def record(token, payload=None, lifetime=3600):
        if payload:
            writes.append(lifetime)
        return original(token, payload, lifetime)

    monkeypatch.setattr(app.state.store, "session", record)
    with TestClient(app, base_url=ORIGIN) as client:
        response = submit(
            client,
            "/auth/email/sign-in",
            email=EMAIL.upper(),
            password=PASSWORD,
            remember="1" if remember else "",
            plan="power_annual",
        )
        assert response.status_code == 303
        assert response.headers["location"] == "/account?plan=power_annual"
        cookie = response.headers["set-cookie"]
        assert ("Max-Age=2592000" in cookie) is remember
        assert "HttpOnly" in cookie and "Secure" in cookie and "private-access" not in cookie
        assert writes == [2592000 if remember else 3600]
        assert calls[0] == (
            "/auth/v1/token?grant_type=password",
            "",
            "POST",
            {"email": EMAIL, "password": PASSWORD},
        )
        assert "private-access" not in client.get("/account?plan=power_annual").text


def test_credentials_and_rate_limit_have_generic_messages(make_app, monkeypatch):
    app = make_app()
    calls = mock_session(monkeypatch, app, error=Denied("private upstream error"))
    with TestClient(app, base_url=ORIGIN) as client:
        first = submit(client, "/auth/email/sign-in", email=EMAIL, password=PASSWORD, plan="annual")
        unknown = submit(
            client,
            "/auth/email/sign-in",
            email="other@example.test",
            password=PASSWORD,
            plan="annual",
        )
        assert first.headers["location"] == unknown.headers["location"]
        error = client.get(first.headers["location"]).text
        assert "That email and password don’t match." in error and "private upstream" not in error
        for _ in range(9):
            assert (
                "error=credentials"
                in submit(
                    client,
                    "/auth/email/sign-in",
                    email=EMAIL.upper(),
                    password=PASSWORD,
                ).headers["location"]
            )
        before = len(calls)
        assert (
            "error=rate"
            in submit(
                client,
                "/auth/email/sign-in",
                email=EMAIL,
                password=PASSWORD,
            ).headers["location"]
        )
        assert len(calls) == before


def test_signup_validates_and_confirms_from_another_browser(make_app, monkeypatch):
    app = make_app()
    calls = mock_session(monkeypatch, app)
    with TestClient(app, base_url=ORIGIN) as client:
        for overrides in ({"name": " "}, {"terms": ""}, {"email": "bad"}, {"password": "short"}):
            form = {"name": "Maya", "terms": "1", "email": EMAIL, "password": PASSWORD}
            response = submit(client, "/auth/email/sign-up", **(form | overrides))
            assert response.headers["location"] == "/signup?error=validation"
        assert not calls
        response = submit(
            client,
            "/auth/email/sign-up",
            name=" Maya ",
            terms="1",
            email=EMAIL,
            password=PASSWORD,
            plan="power_annual",
        )
        assert response.headers["location"] == "/signup/check-email?plan=power_annual"
        assert EMAIL not in response.headers["location"]
        assert "Max-Age=604800" in response.headers["set-cookie"]
        state = app.state.store.session(client.cookies["aedrova_plan"])
        assert state["plan"] == "power_annual"
        assert EMAIL in client.get(response.headers["location"]).text
        route, _, _, data = calls[0]
        assert data["data"] == {"full_name": "Maya"}
        assert data["code_challenge_method"] == "s256"
        target = parse_qs(urlsplit(route).query)["redirect_to"][0]
        assert target == ORIGIN + "/auth/confirmed?plan=power_annual"
        assert submit(client, "/auth/email/resend").status_code == 303
        assert calls[1][0].startswith("/auth/v1/resend?")
        response = client.get("/auth/confirmed?code=callback", follow_redirects=False)
        assert response.headers["location"] == "/account?plan=power_annual"
        assert "aedrova_plan" not in client.cookies
        client.cookies.clear()
        response = client.get(target + "&token_hash=" + HASH, follow_redirects=False)
        assert response.headers["location"] == "/account?plan=power_annual"
        assert calls[-2][3] == {"token_hash": HASH, "type": "email"}


def test_recover_is_generic_and_reset_has_an_isolated_session(make_app, monkeypatch):
    app = make_app()

    def identity(path, token="", *, method="GET", data=None):
        if path.startswith("/auth/v1/recover?"):
            assert parse_qs(urlsplit(path).query)["redirect_to"] == [ORIGIN + "/auth/reset"]
            if data["email"] != EMAIL:
                raise Denied("unknown address")
        elif path == "/auth/v1/verify":
            assert data == {"token_hash": HASH, "type": "recovery"}
            return {"access_token": "recovery-only"}
        else:
            assert (path, token, method, data) == (
                "/auth/v1/user",
                "recovery-only",
                "PUT",
                {"password": PASSWORD},
            )

    monkeypatch.setattr(app.state.identity, "request", identity)
    with TestClient(app, base_url=ORIGIN) as client:
        responses = [
            submit(client, "/auth/email/recover", email=email)
            for email in (EMAIL, "other@example.test")
        ]
        assert {response.headers["location"] for response in responses} == {"/signin?recovery=1"}
        assert (
            "If the account exists, we sent a reset link." in client.get("/signin?recovery=1").text
        )
        response = client.get("/auth/reset?token_hash=" + HASH, follow_redirects=False)
        assert response.headers["location"] == "/auth/reset"
        assert "aedrova_session" not in client.cookies
        assert "New password" in client.get("/auth/reset").text
        assert (
            submit(client, "/auth/reset", password=PASSWORD).headers["location"]
            == "/signin?reset=1"
        )
        assert "Password updated." in client.get("/signin?reset=1").text
        assert (
            submit(client, "/auth/reset", password=PASSWORD).headers["location"]
            == "/signin?error=reset"
        )


def test_disabled_and_waitlist_only_paths(make_app):
    with TestClient(make_app(email_auth_enabled=False), base_url=ORIGIN) as client:
        for endpoint in ("sign-in", "sign-up", "recover", "resend"):
            assert submit(client, "/auth/email/" + endpoint).status_code == 404
    with TestClient(
        make_app(waitlist_only=True, email_auth_enabled=False), base_url=ORIGIN
    ) as client:
        for path in ("/signin", "/signup", "/signup/check-email", "/auth/confirmed", "/auth/reset"):
            assert client.get(path, follow_redirects=False).headers["location"] == "/waitlist"
        assert (
            client.post("/auth/email/sign-in", follow_redirects=False).headers["location"]
            == "/waitlist"
        )



def test_email_auth_remains_available_in_waitlist_mode(make_app):
    with TestClient(make_app(waitlist_only=True), base_url=ORIGIN) as client:
        for path in ("/signin", "/signup"):
            assert client.get(path, follow_redirects=False).status_code == 200
        assert client.post("/auth/email/sign-in", data={"email": EMAIL}).status_code == 403
        assert client.get("/account", follow_redirects=False).headers["location"] == "/signin"
        assert client.get("/welcome", follow_redirects=False).headers["location"] == "/waitlist"

def test_auth_form_keeps_same_origin_for_browser_submissions(make_app):
    with TestClient(make_app(), base_url=ORIGIN) as client:
        for path in ("/signin", "/signup"):
            assert client.get(path).headers["referrer-policy"] == "same-origin"
        assert client.get("/plans").headers["referrer-policy"] == "no-referrer"


def test_csrf_rejects_missing_token_and_foreign_origin(make_app):
    with TestClient(make_app(), base_url=ORIGIN) as client:
        assert client.post("/auth/email/sign-in", data={"email": EMAIL}).status_code == 403
        client.get("/signin")
        assert (
            client.post(
                "/auth/email/sign-in",
                data={"csrf": client.cookies.get(CSRF)},
                headers={"Origin": "https://other.example"},
            ).status_code
            == 403
        )


def test_unconfirmed_credentials_have_a_confirmation_prompt(make_app, monkeypatch):
    from aedrova_site.services import IdentityRejected

    app = make_app()
    mock_session(monkeypatch, app, error=IdentityRejected(unconfirmed=True))
    with TestClient(app, base_url=ORIGIN) as client:
        result = submit(client, "/auth/email/sign-in", email=EMAIL, password=PASSWORD)
        assert result.headers["location"] == "/signin?error=unconfirmed"
        assert "Confirm your email first." in client.get(result.headers["location"]).text


def test_remembered_session_rotates_access_without_changing_cookie(make_app, monkeypatch):
    app = make_app()
    original = mock_session(monkeypatch, app)
    base_request = app.state.identity.request

    def identity(path, token="", *, method="GET", data=None):
        if path == "/auth/v1/token?grant_type=refresh_token":
            assert data == {"refresh_token": "private-refresh"}
            return {"access_token": "new-access", "refresh_token": "new-refresh"}
        if path == "/auth/v1/token?grant_type=password":
            return dict(base_request(path, token, method=method, data=data), expires_in=1)
        return base_request(path, token, method=method, data=data)

    monkeypatch.setattr(app.state.identity, "request", identity)
    with TestClient(app, base_url=ORIGIN) as client:
        assert (
            submit(
                client, "/auth/email/sign-in", email=EMAIL, password=PASSWORD, remember="1"
            ).status_code
            == 303
        )
        stored_token = client.cookies["aedrova_session"]
        app.state.identity.workspaces = lambda token: [token]
        response = client.get("/api/workspaces")
        assert response.status_code == 200
        assert response.json() == ["new-access"]
        assert client.cookies["aedrova_session"] == stored_token
        assert app.state.store.session(stored_token)["refresh_token"] == "new-refresh"
        assert original[0][0].endswith("grant_type=password")
