"""Preview images: passed through from Google, never stored."""

import base64
import builtins
import json
import time
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import text

from aedrova_site.app import create_app
from aedrova_site.config import Config
from aedrova_site.store import Denied

HEADERS = {"authorization": "Bearer fixture"}
ACCOUNT = "ada@example.com"
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 64


class Env:
    pass


def build(tmp_path, *, enabled=True):
    app = create_app(
        Config(
            database=f"sqlite:///{tmp_path / 'preview.db'}",
            encryption_key=Fernet.generate_key().decode(),
            dots_enabled=True,
            google_docs_enabled=enabled,
            google_bud_client_id="client.apps.googleusercontent.com",
            google_bud_client_secret="client-secret",
        )
    )
    env = Env()
    env.app, env.workspace, env.user = app, str(uuid4()), "u-member"
    env.role = "member"
    env.calls = []
    env.image = PNG
    env.thumbnail_status = 200
    env.pages = ["p1", "p2"]
    env.link = "https://lh3.googleusercontent.com/thumb=s220"

    def require(_token, workspace, billing=False):
        if env.role == "outsider":
            raise Denied("You are not a member of this workspace.")
        return {"id": env.user, "workspace_role": env.role}

    app.state.identity.user = MagicMock(return_value={"id": env.user})
    app.state.identity.require = MagicMock(side_effect=require)
    connections = app.state.dots.connections

    def transport(request):
        env.calls.append(request)
        url = request.url
        host = url.host
        if host == "evil.example.com":
            raise AssertionError("credentials sent to a non-Google host")
        authorized = request.headers.get("authorization") == "Bearer google-access"
        if host.endswith("googleusercontent.com") or host == "docs.google.com":
            assert authorized
            return httpx.Response(200, content=env.image, headers={"content-type": "image/png"})
        assert authorized
        path = url.path
        if path.startswith("/drive/v3/files/"):
            if env.thumbnail_status != 200:
                return httpx.Response(env.thumbnail_status, json={"error": {"message": "secret"}})
            return httpx.Response(200, json={"thumbnailLink": env.link})
        if path.startswith("/v1/presentations/") and path.endswith("/thumbnail"):
            if env.thumbnail_status != 200:
                return httpx.Response(env.thumbnail_status, json={"error": {"message": "secret"}})
            return httpx.Response(
                200, json={"contentUrl": "https://lh3.googleusercontent.com/slide", "width": 1}
            )
        if path.startswith("/v1/presentations/"):
            return httpx.Response(200, json={"slides": [{"objectId": p} for p in env.pages]})
        return httpx.Response(404)

    connections.transport = httpx.MockTransport(transport)
    secret = json.dumps(
        {
            "kind": "oauth",
            "access": "google-access",
            "refresh": "google-refresh",
            "token_expires": int(time.time()) + 3000,
        }
    )
    connections.workspace.upsert(
        env.workspace,
        "google",
        ACCOUNT,
        "u-connector",
        "oauth",
        connections.store.cipher.encrypt(secret.encode()).decode(),
        int(time.time()) + 86400,
        "openid drive.file",
    )
    files = connections.google_files
    files.add(env.workspace, "doc1", "docs", "Plan", "picked", ACCOUNT, "u-connector")
    files.add(env.workspace, "deck1", "slides", "Deck", "picked", ACCOUNT, "u-connector")
    files.add(env.workspace, "sheet1", "sheets", "Budget", "picked", ACCOUNT, "u-connector")
    files.add(env.workspace, "old1", "docs", "Old", "picked", "other@example.com", "u-connector")
    return env


@pytest.fixture
def env(tmp_path):
    env = build(tmp_path)
    with TestClient(env.app) as client:
        env.client = client
        yield env


def get(env, file, **extra):
    return env.client.get(
        "/api/buds/google/preview",
        params={"workspace": env.workspace, "file": file, **extra},
        headers=HEADERS,
    )


def test_member_gets_a_doc_preview_as_base64_png(env):
    r = get(env, "doc1")
    assert r.status_code == 200
    assert r.json() == {"mime": "image/png", "data": base64.b64encode(PNG).decode()}
    assert r.headers["cache-control"] == "no-store"
    image = [c for c in env.calls if c.url.host == "lh3.googleusercontent.com"]
    assert str(image[0].url).endswith("=s800")


def test_member_gets_a_slide_preview(env):
    r = get(env, "deck1", slide=2)
    assert r.status_code == 200 and r.json()["mime"] == "image/png"
    thumb = [c for c in env.calls if c.url.path.endswith("/thumbnail")][0]
    assert "/pages/p2/thumbnail" in thumb.url.path
    assert thumb.url.params["thumbnailProperties.thumbnailSize"] == "MEDIUM"


@pytest.mark.parametrize("slide", [None, 0, 3, "x"])
def test_slide_number_required_and_in_range(env, slide):
    extra = {} if slide is None else {"slide": slide}
    assert get(env, "deck1", **extra).status_code == 404


def test_sheets_have_no_preview(env):
    assert get(env, "sheet1").status_code == 404


def test_guest_and_non_member_are_refused(env):
    env.role = "guest"
    assert get(env, "doc1").status_code == 403
    env.role = "outsider"
    assert get(env, "doc1").status_code == 403


def test_unlisted_and_other_account_files_are_refused(env):
    assert get(env, "nope").status_code == 403
    assert get(env, "old1").status_code == 403
    assert not [c for c in env.calls if c.url.host != "testserver"]


def test_google_failure_is_a_plain_404(env):
    for status in (404, 403):
        env.thumbnail_status = status
        for r in (get(env, "doc1"), get(env, "deck1", slide=1)):
            assert r.status_code == 404 and "secret" not in r.text


def test_oversize_image_is_404(env):
    env.image = b"x" * (2 * 1024 * 1024 + 1)
    assert get(env, "doc1").status_code == 404


def test_link_to_a_non_google_host_never_gets_the_token(env):
    env.link = "https://evil.example.com/thumb=s220"
    assert get(env, "doc1").status_code == 404
    env.link = "http://lh3.googleusercontent.com/thumb=s220"
    assert get(env, "doc1").status_code == 404


def test_nothing_is_written_to_the_database_or_disk(env, monkeypatch):
    store = env.app.state.dots.connections.store

    def counts():
        with store.tx(write=False) as db:
            names = [
                r[0]
                for r in db.execute(
                    text("SELECT name FROM sqlite_master WHERE type='table'")
                ).all()
            ]
            # "limits" is the request rate counter, which holds no document data.
            return {
                n: db.execute(text(f'SELECT COUNT(*) FROM "{n}"')).scalar()
                for n in names
                if n != "limits"
            }

    before = counts()
    opened = []
    real = builtins.open
    monkeypatch.setattr(
        builtins, "open", lambda f, mode="r", *a, **k: (opened.append((f, mode)), real(f, mode, *a, **k))[1]  # noqa: E501
    )
    assert get(env, "doc1").status_code == 200
    assert get(env, "deck1", slide=1).status_code == 200
    monkeypatch.undo()
    assert counts() == before
    assert not [o for o in opened if any(c in o[1] for c in "wax+")]


def test_flag_off_is_404(tmp_path):
    env = build(tmp_path, enabled=False)
    with TestClient(env.app) as client:
        env.client = client
        assert get(env, "doc1").status_code == 404
