from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient

from aedrova_site.app import create_app
from aedrova_site.config import Config
from scripts.remove_waitlist import remove_registration


@pytest.fixture
def client(tmp_path):
    app = create_app(
        Config(database=f"sqlite:///{tmp_path / 'privacy.sqlite3'}", waitlist_only=True)
    )
    with TestClient(app) as instance:
        yield instance
    app.state.store.engine.dispose()


class Links(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "a" and "href" in values:
            self.links.append(values["href"])
        if "id" in values:
            self.ids.add(values["id"])


def test_trust_destinations_and_local_anchors_work_without_opening_checkout(client):
    pages = [
        "/privacy",
        "/terms",
        "/support",
        "/data-controls",
        "/security",
        "/cookies",
        "/subprocessors",
        "/acceptable-use",
    ]
    parsed = {}
    for path in pages:
        response = client.get(path)
        assert response.status_code == 200
        assert "contact@aedrova.com" in response.text
        assert "Footer navigation" in response.text
        parsed[path] = Links()
        parsed[path].feed(response.text)
        assert 'href="/account?plan=' not in response.text
    for path, parser in parsed.items():
        for href in parser.links:
            target, _, anchor = href.partition("#")
            target = target or path
            if target in parsed and anchor:
                assert anchor in parsed[target].ids, href
    assert "one-click automated erase/export" in client.get("/data-controls").text
    assert "not a live uptime monitor" in client.get("/security").text
    assert "tel:" not in client.get("/support").text


def test_verified_waitlist_removal_preserves_auth_and_other_registrations(client):
    store = client.app.state.store
    store.session("u1", {"kind": "account", "email": "person@example.com"})
    store.session("u2", {"kind": "waitlist", "email": "other@example.com"})
    store.session("u3", {"kind": "waitlist", "email": "person@example.com"})
    store.session("u4", {"kind": "waitlist", "email": "PERSON@example.com"})
    assert remove_registration(store, " Person@example.com ") == 2
    assert remove_registration(store, "person@example.com") == 0
    assert store.session("u1")["kind"] == "account"
    assert store.session("u2")["email"] == "other@example.com"
    with pytest.raises(ValueError):
        remove_registration(store, "")


def test_waitlist_removal_rolls_back_if_any_record_cannot_be_decrypted(client):
    from cryptography.fernet import InvalidToken
    from sqlalchemy import text

    store = client.app.state.store
    store.session("valid", {"kind": "waitlist", "email": "person@example.com"})
    store.session("damaged", {"kind": "waitlist", "email": "other@example.com"})
    from aedrova_site.store import digest

    with store.tx() as db:
        db.execute(
            text("UPDATE sessions SET payload='invalid' WHERE id=:id"), {"id": digest("damaged")}
        )
    with pytest.raises(InvalidToken):
        remove_registration(store, "person@example.com")
    assert store.session("valid")["email"] == "person@example.com"


def test_privacy_and_subprocessors_name_linear_and_explain_browser_tools(client):
    browser = (
        "Browser tools open in your own browser. Aedrova stores no password or token for them. "
        "Page content a Bud reads there is sent to the selected AI provider."
    )
    for path in ("/privacy", "/subprocessors"):
        text = client.get(path).text
        assert "Linear" in text, path
        assert browser in text, path


def test_subprocessors_lists_the_services_the_deployed_backend_calls(client):
    text = client.get("/subprocessors").text
    for service in ("OpenRouter", "Apple", "Firebase Cloud Messaging", "R2"):
        assert service in text, service
    for vendor in ("xAI", "DeepSeek", "Qwen", "Z.ai", "Moonshot AI", "Mistral", "MiniMax"):
        assert vendor in text, vendor
    assert "zero data retention" in text
    assert "Updated December 14, 2026" in text


GOOGLE_FILES = (
    "Buds can read, create and edit Google Docs, Slides and Sheets for a workspace that connects Google."  # noqa: E501
)
GOOGLE_ACCESS = (
    "Aedrova can open only the files a person picks with Google Picker and the files a Bud creates "
    "in a Bud folder you choose."
)
GOOGLE_STORED = (
    "Aedrova stores the file list (file ID, title, app, whether it was picked or created, who added it, "  # noqa: E501
    "the Google account and the Bud folder you chose by ID and name) and "
    "approval cards that hold only the changed section. It does not keep copies of your files or preview "  # noqa: E501
    "images. Text a Bud reads or writes is saved with that task's history, like other Bud tasks."
)
GOOGLE_PROVIDER = "Document text a Bud reads from Google is sent to the selected AI provider."
GOOGLE_DISCONNECT = (
    "Disconnecting Google stops new use right away. A task already running can finish with its current access, "  # noqa: E501
    "which lasts up to an hour."
)


def test_privacy_and_subprocessors_name_google_docs_slides_and_sheets(client):
    for path in ("/privacy", "/subprocessors"):
        text = client.get(path).text.replace("&#39;", "'")
        assert GOOGLE_FILES in text, path
        assert GOOGLE_ACCESS in text, path
        assert GOOGLE_STORED in text, path
        assert "does not store copies of documents" not in text, path
        assert GOOGLE_PROVIDER in text, path
        assert GOOGLE_DISCONNECT in text, path
        assert "Edits to files you picked ask first." in text, path
        assert "Updated December 14, 2026" in text, path


def test_google_tool_icons_are_svgs_embedding_a_png():
    from pathlib import Path

    tools = Path(__file__).resolve().parents[1] / "aedrova_site" / "static" / "tools"
    for name in ("google-docs", "google-slides", "google-sheets", "googledrive"):
        svg = (tools / (name + ".svg")).read_text()
        assert svg.lstrip().startswith("<svg"), name
        assert "<image" in svg and "data:image/png;base64," in svg, name


def test_google_drive_attribution_is_in_the_license_and_the_trust_page():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    sentence = "Google Drive is a trademark of Google Inc. Use of this trademark is subject to Google Permissions."  # noqa: E501
    assert sentence in (root / "aedrova_site" / "static" / "tools" / "LICENSE.md").read_text()
    assert sentence in (root / "aedrova_site" / "templates" / "trust.html").read_text()
