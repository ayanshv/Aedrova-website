"""Google Docs, Slides and Sheets: catalog entries behind one shared Google connection."""

from unittest.mock import MagicMock

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_bud_write_tools import FakeConnections

from aedrova_site.bud_providers import (
    CATALOG,
    GOOGLE_APPS,
    META,
    connection_provider,
    fits,
    is_google,
)
from aedrova_site.bud_roles import ROLES
from aedrova_site.bud_tools import registry
from aedrova_site.config import Config

BEARER = {"authorization": "Bearer fixture"}


def test_google_apps_fit_every_role_and_recommend_some():
    for app in GOOGLE_APPS:
        assert all(fits(app, role) for role in ROLES)
    recommended = {app: {role for role, on in META[app].roles.items() if on} for app in GOOGLE_APPS}
    assert recommended["google_docs"] == {"product", "research", "marketing"}
    assert recommended["google_slides"] == {"product", "marketing"}
    assert recommended["google_sheets"] == {"finance", "product", "marketing"}


def test_google_apps_share_one_connection():
    assert {connection_provider(p) for p in GOOGLE_APPS} == {"google"}
    assert connection_provider("notion") == "notion"
    assert all(is_google(p) for p in GOOGLE_APPS) and not is_google("notion")
    assert CATALOG["google"][0] == "Google" and META["google"].kind == "native"
    assert [CATALOG[p][0] for p in GOOGLE_APPS] == ["Google Docs", "Google Slides", "Google Sheets"]
    assert all("Nothing else in your Drive." in CATALOG[p][2] for p in GOOGLE_APPS)


def test_google_settings_default_off_and_empty():
    config = Config()
    assert config.google_docs_enabled is False
    assert config.google_bud_client_id == "" and config.google_bud_client_secret == ""
    assert config.google_picker_api_key == "" and config.google_picker_app_id == ""


@pytest.fixture
def throwaway_tool():
    tool = registry.register(
        registry.Tool(
            "google_docs.test_list_files",
            "google_docs",
            "List files",
            "List the Google files shared with Aedrova.",
            {"type": "object", "properties": {}},
            "read",
            "low",
            frozenset(),
            lambda *args: {},
            None,
            None,
        )
    )
    yield tool
    registry._TOOLS.pop(tool.name, None)


def listed(result):
    return {t.name for t, _ in result.available} | {b["name"] for b in result.blocked}


def test_google_tools_use_the_google_row(throwaway_tool):
    dot = {"version": 1, "role": "Research"}
    connections = FakeConnections("google", "workspace", "", Config(google_docs_enabled=True))
    result = registry.toolset(connections, dot, "u", live=False)
    assert any(t.name == "google_docs.test_list_files" for t, _ in result.available)
    # The app's own provider name never matches a row.
    own = FakeConnections("google_docs", "workspace", "", Config(google_docs_enabled=True))
    result = registry.toolset(own, dot, "u", live=False)
    assert not result.available
    assert {b["reason"] for b in result.blocked if b["name"] == throwaway_tool.name} == {
        "not connected"
    }


def test_flag_off_offers_and_blocks_no_google_tool(throwaway_tool):
    dot = {"version": 1, "role": "Research"}
    connections = FakeConnections("google", "workspace", "", Config())
    assert "google_docs.test_list_files" not in listed(registry.toolset(connections, dot, "u"))


def make_app(tmp_path, **flags):
    from aedrova_site.app import create_app

    app = create_app(
        Config(
            database=f"sqlite:///{tmp_path / 'google.db'}",
            encryption_key=Fernet.generate_key().decode(),
            dots_enabled=True,
            **flags,
        )
    )
    app.state.identity.user = MagicMock(return_value={"id": "owner"})
    return app


def test_flag_off_hides_everything_google(tmp_path):
    with TestClient(make_app(tmp_path)) as client:
        providers = client.get("/api/buds/connectors", headers=BEARER).json()["providers"]
        assert not any(
            p["id"].startswith("google") and p["id"] != "google_scholar" for p in providers
        )
        assert client.get("/api/buds/features", headers=BEARER).json()["google_docs"] is False
        dots = client.get("/api/dots/providers", headers=BEARER).json()["providers"]
        assert not any(p["id"] in {*GOOGLE_APPS, "google"} for p in dots)


def test_flag_on_shows_the_three_apps_but_not_the_connection(tmp_path):
    with TestClient(make_app(tmp_path, google_docs_enabled=True)) as client:
        providers = client.get("/api/buds/connectors", headers=BEARER).json()["providers"]
        ids = [p["id"] for p in providers]
        assert all(p in ids for p in GOOGLE_APPS) and "google" not in ids
        assert client.get("/api/buds/features", headers=BEARER).json()["google_docs"] is True


def google_entries(tmp_path, **flags):
    with TestClient(make_app(tmp_path, google_docs_enabled=True, **flags)) as client:
        providers = client.get("/api/buds/connectors", headers=BEARER).json()["providers"]
    return [p for p in providers if p["id"] in GOOGLE_APPS]


def test_configured_google_offers_sign_in_on_all_three_apps(tmp_path):
    entries = google_entries(
        tmp_path, google_bud_client_id="client", google_bud_client_secret="secret-testing"
    )
    assert len(entries) == 3
    for entry in entries:
        assert entry["oauth_available"] is True, entry["id"]
        assert entry["oauth_supported"] is True, entry["id"]
        assert entry["oauth_setup_hint"] == ""


def test_google_without_its_client_secret_stays_unavailable(tmp_path):
    for entry in google_entries(tmp_path, google_bud_client_id="client"):
        assert entry["oauth_available"] is False
        assert "OAuth app" in entry["oauth_setup_hint"]
