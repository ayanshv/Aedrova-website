"""Picking Google files and the Bud folder: who may, what is checked, what is returned."""

import json
import time
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from aedrova_site.app import create_app
from aedrova_site.config import Config
from aedrova_site.store import Denied

DOC = "application/vnd.google-apps.document"
SHEET = "application/vnd.google-apps.spreadsheet"
SLIDES = "application/vnd.google-apps.presentation"
FOLDER = "application/vnd.google-apps.folder"
HEADERS = {"authorization": "Bearer fixture"}
ACCOUNT = "ada@example.com"


class Env:
    pass


def build(tmp_path, *, enabled=True, left=3000):
    app = create_app(
        Config(
            database=f"sqlite:///{tmp_path / 'picker.db'}",
            encryption_key=Fernet.generate_key().decode(),
            dots_enabled=True,
            google_docs_enabled=enabled,
            google_picker_api_key="picker-key",
            google_picker_app_id="1234567",
            google_bud_client_id="client.apps.googleusercontent.com",
            google_bud_client_secret="client-secret",
        )
    )
    env = Env()
    env.app, env.workspace, env.connector, env.member = app, str(uuid4()), "u-connector", "u-other"
    env.me = {"id": env.connector}
    env.admin = False
    env.drive = {}
    env.calls = []

    def user(_token):
        return {"id": env.me["id"]}

    def require(_token, workspace, billing=False):
        if billing and not env.admin:
            raise Denied("Only an authorized workspace owner or admin can manage billing.")
        return {"id": env.me["id"], "workspace_role": env.me.get("role", "member")}

    app.state.identity.user = MagicMock(side_effect=user)
    app.state.identity.require = MagicMock(side_effect=require)
    connections = app.state.dots.connections

    def transport(request):
        env.calls.append(request)
        assert request.headers["authorization"] == "Bearer google-access"
        if request.method == "POST":
            body = json.loads(request.content)
            return httpx.Response(
                200, json={"id": "new-folder", "name": body["name"], "mimeType": body["mimeType"]}
            )
        file_id = request.url.path.rsplit("/", 1)[1]
        found = env.drive.get(file_id)
        if not found:
            return httpx.Response(404, json={"error": {"code": 404}})
        return httpx.Response(200, json={"id": file_id, **found})

    connections.transport = httpx.MockTransport(transport)
    secret = json.dumps(
        {
            "kind": "oauth",
            "access": "google-access",
            "refresh": "google-refresh",
            "token_expires": int(time.time()) + left,
        }
    )
    connections.workspace.upsert(
        env.workspace,
        "google",
        ACCOUNT,
        env.connector,
        "oauth",
        connections.store.cipher.encrypt(secret.encode()).decode(),
        int(time.time()) + 86400,
        "openid drive.file",
    )
    return env


@pytest.fixture
def env(tmp_path):
    env = build(tmp_path)
    with TestClient(env.app) as client:
        env.client = client
        yield env


def post(env, path, **body):
    return env.client.post(path, json={"workspace": env.workspace, **body}, headers=HEADERS)


def test_token_for_the_connector_has_no_refresh_token(env):
    r = post(env, "/api/buds/google/picker/token")
    assert r.status_code == 200
    data = r.json()
    assert data["token"] == "google-access" and data["api_key"] == "picker-key"
    assert data["app_id"] == "1234567" and data["owner_name"] == ACCOUNT
    assert data["expires_in"] > 0
    assert set(data) == {"token", "expires_in", "api_key", "app_id", "owner_name"}
    assert "refresh" not in r.text and "google-refresh" not in r.text


def test_token_refused_for_a_plain_member_and_allowed_for_an_admin(env):
    env.me["id"] = env.member
    r = post(env, "/api/buds/google/picker/token")
    assert r.status_code == 403
    assert r.json()["error"] == f"Ask {ACCOUNT} to add files from Google."
    env.admin = True
    r = post(env, "/api/buds/google/picker/token")
    assert r.status_code == 200 and "refresh" not in r.text


def test_token_refused_without_a_google_connection(env):
    env.app.state.dots.connections.workspace.rows(env.workspace)
    other = str(uuid4())
    r = env.client.post("/api/buds/google/picker/token", json={"workspace": other}, headers=HEADERS)
    assert r.status_code == 403


def test_files_are_added_after_drive_confirms_google_types(env):
    env.drive = {
        "d1": {"name": "Plan", "mimeType": DOC},
        "s1": {"name": "Budget", "mimeType": SHEET},
        "p1": {"name": "Deck", "mimeType": SLIDES},
    }
    r = post(env, "/api/buds/google/files", ids=["d1", "s1", "p1"])
    assert r.status_code == 200
    assert r.json()["added"] == [
        {"file_id": "d1", "app": "docs", "title": "Plan"},
        {"file_id": "s1", "app": "sheets", "title": "Budget"},
        {"file_id": "p1", "app": "slides", "title": "Deck"},
    ]
    row = env.app.state.dots.connections.google_files.get(env.workspace, "d1")
    assert row["origin"] == "picked" and row["account"] == ACCOUNT
    assert row["added_by"] == env.connector
    assert all(
        "fields=id%2Cname%2CmimeType" in str(c.url) or "fields=id,name,mimeType" in str(c.url)
        for c in env.calls
    )


def test_files_refuse_non_google_mime_and_missing_ids_and_add_nothing(env):
    env.drive = {
        "pdf": {"name": "x.pdf", "mimeType": "application/pdf"},
        "d1": {"name": "Plan", "mimeType": DOC},
    }
    assert post(env, "/api/buds/google/files", ids=["d1", "pdf"]).status_code == 403
    assert post(env, "/api/buds/google/files", ids=["d1", "gone"]).status_code == 403
    assert env.app.state.dots.connections.google_files.list(env.workspace) == []


def test_files_refused_for_plain_member(env):
    env.drive = {"d1": {"name": "Plan", "mimeType": DOC}}
    env.me["id"] = env.member
    assert post(env, "/api/buds/google/files", ids=["d1"]).status_code == 403
    assert env.app.state.dots.connections.google_files.list(env.workspace) == []


def test_members_read_the_list_and_only_admins_or_connector_remove(env):
    env.drive = {"d1": {"name": "Plan", "mimeType": DOC}}
    post(env, "/api/buds/google/files", ids=["d1"])
    env.me["id"] = env.member
    listed = env.client.get(
        "/api/buds/google/files", params={"workspace": env.workspace}, headers=HEADERS
    )
    assert listed.status_code == 200
    assert [f["file_id"] for f in listed.json()["files"]] == ["d1"]
    assert (
        env.client.delete(
            "/api/buds/google/files/d1", params={"workspace": env.workspace}, headers=HEADERS
        ).status_code
        == 403
    )
    env.me["id"] = env.connector
    assert (
        env.client.delete(
            "/api/buds/google/files/d1", params={"workspace": env.workspace}, headers=HEADERS
        ).status_code
        == 200
    )
    assert env.app.state.dots.connections.google_files.list(env.workspace) == []


def test_folder_must_be_a_folder(env):
    env.drive = {
        "d1": {"name": "Plan", "mimeType": DOC},
        "f1": {"name": "Work", "mimeType": FOLDER},
    }
    assert post(env, "/api/buds/google/folder", folder_id="d1").status_code == 403
    r = post(env, "/api/buds/google/folder", folder_id="f1")
    assert r.status_code == 200 and r.json() == {"folder_id": "f1", "name": "Work"}
    saved = env.app.state.dots.connections.google_files.folder(env.workspace)
    assert saved["folder_id"] == "f1" and saved["account"] == ACCOUNT


def test_folder_create_makes_aedrova_and_saves_it(env):
    r = post(env, "/api/buds/google/folder/create")
    assert r.status_code == 200 and r.json() == {"folder_id": "new-folder", "name": "Aedrova"}
    sent = json.loads(env.calls[-1].content)
    assert sent == {"name": "Aedrova", "mimeType": FOLDER}
    assert (
        env.app.state.dots.connections.google_files.folder(env.workspace)["folder_id"]
        == "new-folder"
    )
    env.me["id"] = env.member
    assert post(env, "/api/buds/google/folder/create").status_code == 403


def test_status_shows_connector_and_who_can_pick(env):
    env.me["id"] = env.member
    r = env.client.get(
        "/api/buds/google/status", params={"workspace": env.workspace}, headers=HEADERS
    )
    assert r.json() == {
        "connected": True,
        "connector_user": env.connector,
        "connector_email": ACCOUNT,
        "can_pick": False,
        "folder": None,
    }
    env.me["id"] = env.connector
    env.drive = {"f1": {"name": "Work", "mimeType": FOLDER}}
    post(env, "/api/buds/google/folder", folder_id="f1")
    r = env.client.get(
        "/api/buds/google/status", params={"workspace": env.workspace}, headers=HEADERS
    )
    assert r.json()["can_pick"] is True and r.json()["folder"] == {"id": "f1", "name": "Work"}
    unknown = env.client.get(
        "/api/buds/google/status", params={"workspace": str(uuid4())}, headers=HEADERS
    )
    assert unknown.json() == {
        "connected": False,
        "connector_user": None,
        "connector_email": None,
        "can_pick": False,
        "folder": None,
    }


def test_picker_page_copy_and_csp(env):
    r = env.client.get(
        "/buds/google/picker", params={"workspace": env.workspace, "mode": "files"}, headers=HEADERS
    )
    assert r.status_code == 200
    assert "Add files from Google" in r.text and f"Showing {ACCOUNT}'s Google Drive" in r.text
    csp = r.headers["content-security-policy"]
    assert "https://apis.google.com" in csp and "https://docs.google.com" in csp
    assert "script-src 'self' https://apis.google.com" in csp
    assert "frame-src https://docs.google.com" in csp
    assert "unsafe-inline" not in csp and "*" not in csp
    folder = env.client.get(
        "/buds/google/picker",
        params={"workspace": env.workspace, "mode": "folder"},
        headers=HEADERS,
    )
    assert "Pick a folder for Bud files" in folder.text
    assert "Create a folder named Aedrova" in folder.text
    env.me["id"] = env.member
    denied = env.client.get(
        "/buds/google/picker", params={"workspace": env.workspace}, headers=HEADERS
    )
    assert (
        denied.status_code == 403
        and "apis.google.com" not in denied.headers["content-security-policy"]
    )


def test_other_pages_do_not_allow_google_hosts(env):
    r = env.client.get("/signin")
    assert "google.com" not in r.headers["content-security-policy"]


def test_every_route_is_404_while_the_flag_is_off(tmp_path):
    env = build(tmp_path, enabled=False)
    with TestClient(env.app) as client:
        ws = env.workspace
        assert (
            client.get("/buds/google/picker", params={"workspace": ws}, headers=HEADERS).status_code
            == 404
        )
        assert (
            client.get(
                "/api/buds/google/status", params={"workspace": ws}, headers=HEADERS
            ).status_code
            == 404
        )
        assert (
            client.get(
                "/api/buds/google/files", params={"workspace": ws}, headers=HEADERS
            ).status_code
            == 404
        )
        assert (
            client.delete(
                "/api/buds/google/files/x", params={"workspace": ws}, headers=HEADERS
            ).status_code
            == 404
        )
        for path, body in [
            ("/api/buds/google/picker/token", {}),
            ("/api/buds/google/files", {"ids": ["a"]}),
            ("/api/buds/google/folder", {"folder_id": "a"}),
            ("/api/buds/google/folder/create", {}),
        ]:
            r = client.post(path, json={"workspace": ws, **body}, headers=HEADERS)
            assert r.status_code == 404, path


def refreshing(env):
    seen = []

    def reply(request):
        seen.append(request)
        return httpx.Response(
            200,
            json={"access_token": "google-fresh", "token_type": "Bearer", "expires_in": 3599},
        )

    env.app.state.dots.connections.oauth.client = httpx.Client(transport=httpx.MockTransport(reply))
    return seen


def test_token_with_90_seconds_left_is_refreshed_and_reports_real_lifetime(tmp_path):
    env = build(tmp_path, left=90)
    seen = refreshing(env)
    with TestClient(env.app) as client:
        r = client.post(
            "/api/buds/google/picker/token", json={"workspace": env.workspace}, headers=HEADERS
        )
    assert r.status_code == 200 and len(seen) == 1
    data = r.json()
    assert data["token"] == "google-fresh" and 3500 < data["expires_in"] <= 3599
    assert "refresh" not in r.text and "google-refresh" not in r.text


def test_token_with_50_minutes_left_is_not_refreshed(tmp_path):
    env = build(tmp_path, left=3000)
    seen = refreshing(env)
    with TestClient(env.app) as client:
        r = client.post(
            "/api/buds/google/picker/token", json={"workspace": env.workspace}, headers=HEADERS
        )
    assert seen == []
    assert r.json()["token"] == "google-access" and 2990 <= r.json()["expires_in"] <= 3000


SIGN_IN = "Sign in on aedrova.com, then choose Add files from Google again."


def test_picker_opened_while_signed_out_shows_the_sign_in_page(env):
    r = env.client.get("/buds/google/picker", params={"workspace": env.workspace})
    assert r.status_code == 401
    assert SIGN_IN in r.text.replace("&#39;", "'")
    assert 'href="/signin"' in r.text
    assert "apis.google.com" not in r.headers["content-security-policy"]


def test_picker_signed_out_stays_404_while_the_flag_is_off(tmp_path):
    env = build(tmp_path, enabled=False)
    with TestClient(env.app) as client:
        r = client.get("/buds/google/picker", params={"workspace": env.workspace})
        assert r.status_code == 404


def test_status_hides_a_folder_saved_under_another_google_account(env):
    files = env.app.state.dots.connections.google_files
    files.set_folder(env.workspace, "f-old", "Old work", "someone@example.com", env.connector)
    r = env.client.get(
        "/api/buds/google/status", params={"workspace": env.workspace}, headers=HEADERS
    )
    assert r.json()["connected"] is True and r.json()["folder"] is None
    files.set_folder(env.workspace, "f1", "Work", ACCOUNT, env.connector)
    r = env.client.get(
        "/api/buds/google/status", params={"workspace": env.workspace}, headers=HEADERS
    )
    assert r.json()["folder"] == {"id": "f1", "name": "Work"}


def test_picker_script_says_file_for_one_and_files_for_more():
    from pathlib import Path

    import aedrova_site

    script = (Path(aedrova_site.__file__).parent / "static" / "google-picker.js").read_text()
    assert "'Added 1 file.'" in script
    assert "'Added '+n+' files.'" in script
    assert "'Added '+r.added.length+' files." not in script
