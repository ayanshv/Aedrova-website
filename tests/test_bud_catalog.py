"""Connector catalog metadata: which roles each provider fits, and what the catalog shows."""

from unittest.mock import MagicMock

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from aedrova_site.app import create_app
from aedrova_site.bud_providers import CATALOG, META, Meta, fits
from aedrova_site.bud_roles import role_for

ROLE_KEYS = {"builder", "designer", "marketing", "finance", "research", "product"}


def test_every_catalog_provider_has_meta():
    assert set(META) == set(CATALOG)
    for key, meta in META.items():
        assert isinstance(meta, Meta), key
        assert meta.kind
        if key == "google":  # the shared connection has no roles of its own
            continue
        assert meta.roles and set(meta.roles) <= ROLE_KEYS, key
    assert META["github"].roles == {"builder": True, "product": False}
    assert META["notion"].roles == {
        "designer": True,
        "research": True,
        "product": True,
        "marketing": False,
        "finance": False,
        "builder": False,
    }


def test_fits_uses_role_membership_not_recommendation():
    assert fits("github", "builder") and fits("github", "product")
    assert not fits("github", "finance")
    assert fits("notion", "finance")  # listed, though not recommended
    assert not fits("stripe", "builder")
    assert fits("search", "builder") and fits("figma", "marketing")
    assert not fits("unknown", "builder")


def test_role_for_matches_desktop_aliases_and_fallbacks():
    assert role_for("Finance · Watch revenue") == "finance"
    assert role_for("Engineering") == "builder"
    assert role_for("Navigator · Ship") == "builder"
    assert role_for("design") == "designer"
    assert role_for("Social media helper") == "marketing"
    assert role_for("Roadmap keeper") == "product"
    assert role_for("Market analyst") == "research"
    assert role_for("Chief of vibes") == "builder"
    assert role_for(None) == "builder"


def test_catalog_endpoint_includes_kind_and_roles(tmp_path):
    from aedrova_site.config import Config

    app = create_app(
        Config(
            database=f"sqlite:///{tmp_path / 'catalog.db'}",
            encryption_key=Fernet.generate_key().decode(),
            dots_enabled=True,
        )
    )
    app.state.identity.user = MagicMock(return_value={"id": "owner"})
    with TestClient(app) as client:
        response = client.get("/api/buds/connectors", headers={"authorization": "Bearer fixture"})
    assert response.status_code == 200
    providers = {p["id"]: p for p in response.json()["providers"]}
    assert providers["github"]["kind"] == META["github"].kind
    assert providers["github"]["roles"] == {"builder": True, "product": False}
    assert providers["search"]["roles"] == {
        "research": True,
        "builder": False,
        "designer": False,
        "marketing": False,
        "finance": False,
        "product": False,
    }
    assert all("home" in p for p in providers.values())
