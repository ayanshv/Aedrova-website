"""Connecting Google for Docs, Slides and Sheets: one OAuth grant, one stored connection."""

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from sqlalchemy import text
from test_dots import system as dot_system  # noqa: F401

from aedrova_site.bud_connections import BudConnections
from aedrova_site.bud_oauth import BudOAuth
from aedrova_site.bud_providers import validate_resource
from aedrova_site.store import Denied

CLIENT = "google-client.apps.googleusercontent.com"
SCOPE = "openid email https://www.googleapis.com/auth/drive.file"
GRANTED = (
    "openid https://www.googleapis.com/auth/userinfo.email "
    "https://www.googleapis.com/auth/drive.file"
)


def id_token(**claims):
    claims = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT,
        "exp": int(time.time()) + 3000,
        "email": "ada@example.com",
        "email_verified": True,
        **claims,
    }
    claims = {k: v for k, v in claims.items() if v is not None}
    part = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return "e30." + part + ".sig"


@pytest.fixture
def system(dot_system):  # noqa: F811
    dots, dot, user = dot_system
    dots.config.google_docs_enabled = True
    dots.config.google_bud_client_id = CLIENT
    dots.config.google_bud_client_secret = "google-secret"
    connections = BudConnections(dots)
    seen = []
    reply = {
        "json": dict(
            access_token="google-access-private",
            token_type="Bearer",
            refresh_token="google-refresh-private",
            expires_in=3599,
            scope=GRANTED,
            id_token=id_token(),
        )
    }

    def transport(request):
        seen.append(request)
        return httpx.Response(200, json=reply["json"])

    oauth = BudOAuth(connections, transport=httpx.MockTransport(transport))
    connections.oauth = oauth
    dots.connections = connections
    yield oauth, dot, user, seen, reply
    connections.close()


def started(system, provider="google_slides"):
    oauth, dot, user, *_ = system
    result = oauth.start("session", dot["workspace_id"], dot["id"], provider, "", 720)
    target, payload = oauth.authorize(result["state"], user)
    return result["state"], payload, target


def rows(oauth):
    with oauth.store.tx() as db:
        return db.execute(
            text("SELECT provider, resource, scopes, expires, id FROM workspace_connections")
        ).all()


def test_start_redirects_to_google_with_one_narrow_scope_and_pkce(system):
    oauth, *_ = system
    state, payload, target = started(system)
    parsed = urlparse(target)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == (
        "https://accounts.google.com/o/oauth2/v2/auth"
    )
    params = {k: v[0] for k, v in parse_qs(parsed.query).items()}
    assert params["scope"] == SCOPE
    assert params["access_type"] == "offline" and params["prompt"] == "consent"
    assert "include_granted_scopes" not in params
    assert params["client_id"] == CLIENT and params["state"] == state
    assert params["redirect_uri"] == oauth.redirect("google")
    assert oauth.redirect("google").endswith("/buds/oauth/google/callback")
    expected = (
        base64.urlsafe_b64encode(hashlib.sha256(payload["verifier"].encode()).digest())
        .decode()
        .rstrip("=")
    )
    assert params["code_challenge"] == expected and params["code_challenge_method"] == "S256"
    assert payload["provider"] == "google"


def test_callback_exchanges_at_googles_token_endpoint_and_stores_one_google_row(system):
    oauth, dot, _, seen, _ = system
    state, payload, _ = started(system)
    result = oauth.callback("google", state, payload["proof"], "authorization-code")
    assert result["connected"] is True
    assert str(seen[0].url) == "https://oauth2.googleapis.com/token"
    body = parse_qs(seen[0].content.decode())
    assert body["grant_type"] == ["authorization_code"]
    assert body["code_verifier"] == [payload["verifier"]]
    (row,) = rows(oauth)
    assert (row.provider, row.resource) == ("google", "ada@example.com")
    assert set(row.scopes.split()) == set(GRANTED.split())
    assert 29 * 86400 < row.expires - time.time() <= 30 * 86400
    assert oauth.status("session", state) == {"status": "connected", "connection": row.id}
    with oauth.store.tx() as db:
        raw = str(db.execute(text("SELECT secret FROM workspace_connections")).all())
        raw += str(db.execute(text("SELECT payload FROM bud_oauth")).all())
    assert "google-access-private" not in raw and "google-refresh-private" not in raw


def test_a_second_connect_from_another_app_updates_the_same_row(system):
    oauth, *_ = system
    state, payload, _ = started(system, "google_slides")
    first = oauth.callback("google", state, payload["proof"], "code")["id"]
    state, payload, _ = started(system, "google_docs")
    second = oauth.callback("google", state, payload["proof"], "code")["id"]
    assert first != second
    (row,) = rows(oauth)
    assert (row.provider, row.id) == ("google", second)


@pytest.mark.parametrize(
    "claims",
    [
        {"aud": "someone-else"},
        {"iss": "https://evil.example.com"},
        {"exp": 1},
        {"email": None},
        {"email_verified": False},
    ],
)
def test_id_token_is_checked_before_anything_is_stored(system, claims):
    oauth, _, _, _, reply = system
    reply["json"]["id_token"] = id_token(**claims)
    state, payload, _ = started(system)
    with pytest.raises(Denied):
        oauth.callback("google", state, payload["proof"], "code")
    assert rows(oauth) == []


def test_missing_id_token_is_refused(system):
    oauth, _, _, _, reply = system
    del reply["json"]["id_token"]
    state, payload, _ = started(system)
    with pytest.raises(Denied):
        oauth.callback("google", state, payload["proof"], "code")


def test_wider_or_missing_file_access_is_refused(system):
    oauth, _, _, _, reply = system
    reply["json"]["scope"] = GRANTED + " https://www.googleapis.com/auth/drive"
    state, payload, _ = started(system)
    with pytest.raises(Denied, match="excessive"):
        oauth.callback("google", state, payload["proof"], "code")
    reply["json"]["scope"] = "openid https://www.googleapis.com/auth/userinfo.email"
    state, payload, _ = started(system)
    with pytest.raises(Denied, match="files"):
        oauth.callback("google", state, payload["proof"], "code")
    assert rows(oauth) == []


def test_refresh_uses_the_refresh_token_and_keeps_it_when_google_omits_one(system):
    oauth, _, _, seen, reply = system
    reply["json"] = dict(access_token="google-access-two", token_type="Bearer", expires_in=3599)
    token = oauth.token("google", refresh="google-refresh-private")
    body = parse_qs(seen[-1].content.decode())
    assert str(seen[-1].url) == "https://oauth2.googleapis.com/token"
    assert body["grant_type"] == ["refresh_token"]
    assert body["refresh_token"] == ["google-refresh-private"]
    assert token["access"] == "google-access-two"
    assert token["refresh"] == "google-refresh-private"


def test_flag_off_blocks_the_connect_flow(system):
    oauth, dot, *_ = system
    oauth.config.google_docs_enabled = False
    with pytest.raises(Denied, match="Google tools are not available yet."):
        oauth.start("session", dot["workspace_id"], dot["id"], "google_docs", "", 24)


def test_resource_is_an_email_address():
    for provider in ("google", "google_docs"):
        assert validate_resource(provider, "ada@example.com") == "ada@example.com"
        with pytest.raises(Denied):
            validate_resource(provider, "not an email")


def test_reconnecting_under_another_account_leaves_one_google_row(system):
    oauth, _, _, _, reply = system
    state, payload, _ = started(system)
    oauth.callback("google", state, payload["proof"], "code")
    reply["json"]["id_token"] = id_token(email="bob@example.com")
    state, payload, _ = started(system, "google_docs")
    oauth.callback("google", state, payload["proof"], "code")
    (row,) = rows(oauth)
    assert (row.provider, row.resource) == ("google", "bob@example.com")
