"""Public beta gates fail closed when prices, release or backend configuration drift."""

import hashlib
import json

import pytest

from aedrova_site.config import Config
from aedrova_site.policy import LEGACY_PLAN_POLICY as PLAN_POLICY


def test_owner_approved_policy_cannot_be_silently_changed():
    Config(plans={"monthly": {**PLAN_POLICY["monthly"], "price_id": "price_test"}}).validate()
    with pytest.raises(ValueError, match="policy"):
        Config(
            plans={
                "monthly": {
                    **PLAN_POLICY["monthly"],
                    "price_id": "price_test",
                    "allowance_microusd": 99,
                }
            }
        ).validate()


def test_preview_dmg_cannot_be_public_download(tmp_path):
    path = tmp_path / "preview.dmg"
    path.write_bytes(b"synthetic fixture, not an installer")
    checksum = hashlib.sha256(path.read_bytes()).hexdigest()
    path.with_suffix(".manifest.json").write_text(
        json.dumps({"public_release": False, "sha256": checksum})
    )
    with pytest.raises(ValueError, match="Preview"):
        Config(release_ready=True, download_path=str(path), download_sha256=checksum).validate()


def test_checkout_requires_every_release_billing_and_gateway_gate():
    with pytest.raises(ValueError, match="Checkout requires"):
        Config(checkout_enabled=True).validate()


def test_production_rejects_local_database_and_unencrypted_sessions():
    with pytest.raises(ValueError, match="PostgreSQL"):
        Config(production=True, origin="https://aedrova.example").validate()
    with pytest.raises(ValueError, match="encryption"):
        Config(
            production=True,
            origin="https://aedrova.example",
            database="postgresql+psycopg://example",
        ).validate()


def test_invalid_encryption_key_is_rejected_before_server_startup():
    with pytest.raises(ValueError, match="Fernet key"):
        Config(encryption_key="invalid-fixture-not-a-key").validate()


SUPABASE_URL = (
    "postgresql+psycopg://aedrova_website.cpelagtufyocepnqcqqd:fixture-password"
    "@aws-0-example.pooler.supabase.com:5432/postgres?sslmode=require"
)


def test_restricted_supabase_session_pooler_configuration():
    Config(
        supabase_database=True, database=SUPABASE_URL, db_pool_size=2, db_max_overflow=1
    ).validate()


@pytest.mark.parametrize(
    "database",
    [
        SUPABASE_URL.replace("aedrova_website.cpelagtufyocepnqcqqd", "postgres"),
        SUPABASE_URL.replace(":5432/", ":6543/"),
        SUPABASE_URL.replace("?sslmode=require", ""),
        SUPABASE_URL.replace("postgresql+psycopg", "postgresql"),
        SUPABASE_URL.replace("pooler.supabase.com", "untrusted.example"),
        SUPABASE_URL.replace(":5432/", ":invalid/"),
        "invalid-fixture-password",
    ],
)
def test_supabase_rejects_unsafe_connections_without_exposing_secrets(database):
    with pytest.raises(ValueError) as error:
        Config(
            supabase_database=True, database=database, db_pool_size=2, db_max_overflow=1
        ).validate()
    assert "fixture-password" not in str(error.value)


def test_supabase_pool_leaves_capacity_for_the_desktop():
    with pytest.raises(ValueError, match="three pooled"):
        Config(
            supabase_database=True, database=SUPABASE_URL, db_pool_size=3, db_max_overflow=1
        ).validate()


def staging_config(**changes):
    from cryptography.fernet import Fernet

    values = dict(
        deployment_environment="staging",
        production=True,
        origin="https://staging.aedrova.example",
        supabase_database=True,
        supabase_url="https://abcdefghijklmnopqrst.supabase.co",
        database=SUPABASE_URL.replace("cpelagtufyocepnqcqqd", "abcdefghijklmnopqrst"),
        db_pool_size=1,
        db_max_overflow=0,
        encryption_key=Fernet.generate_key().decode(),
    )
    return Config(**(values | changes))


def test_separate_staging_project_uses_its_own_restricted_role():
    staging_config().validate()
    with pytest.raises(ValueError, match="restricted"):
        staging_config(database=SUPABASE_URL).validate()


@pytest.mark.parametrize(
    "changes",
    [
        {"supabase_url": "https://cpelagtufyocepnqcqqd.supabase.co"},
        {"origin": "https://aedrova.com"},
        {"origin": "https://aedrova-connectors.onrender.com"},
        {"stripe_key": "sk_live_fixture"},
        {"stripe_bud_client_id": "app", "stripe_bud_client_secret": "sk_live_fixture"},
        {"checkout_enabled": True},
        {"release_ready": True},
        {"production": False},
        {"supabase_database": False},
    ],
)
def test_staging_rejects_production_data_origins_money_and_bypass(changes):
    with pytest.raises(ValueError):
        staging_config(**changes).validate()


def test_a_short_push_webhook_secret_is_refused():
    import pytest

    from aedrova_site.config import Config

    with pytest.raises(ValueError, match="push webhook secret"):
        Config(push_webhook_secret="short").validate()


def test_production_may_use_the_auth_custom_domain_for_its_own_project():
    Config(
        supabase_url="https://auth.aedrova.com",
        supabase_database=True,
        database=SUPABASE_URL,
        db_pool_size=2,
        db_max_overflow=1,
    ).validate()


def test_the_auth_custom_domain_cannot_front_another_projects_database():
    other = SUPABASE_URL.replace("cpelagtufyocepnqcqqd", "abcdefghijklmnopqrst")
    with pytest.raises(ValueError, match="Supabase"):
        Config(
            supabase_url="https://auth.aedrova.com",
            supabase_database=True,
            database=other,
            db_pool_size=2,
            db_max_overflow=1,
        ).validate()


def test_other_custom_domains_are_still_refused():
    with pytest.raises(ValueError, match="hosted Supabase"):
        Config(
            supabase_url="https://auth.example.com",
            supabase_database=True,
            database=SUPABASE_URL,
            db_pool_size=2,
            db_max_overflow=1,
        ).validate()


def test_staging_cannot_use_the_production_auth_custom_domain():
    with pytest.raises(ValueError, match="production Supabase"):
        staging_config(supabase_url="https://auth.aedrova.com").validate()


def test_linear_and_supabase_mcp_flags_load_from_env_and_deploy_off(monkeypatch):
    from pathlib import Path

    root = Path(__file__).resolve().parent.parent
    assert Config().linear_mcp is False and Config().supabase_mcp is False
    monkeypatch.setenv("AEDROVA_LINEAR_MCP", "true")
    monkeypatch.setenv("AEDROVA_SUPABASE_MCP", "true")
    loaded = Config.load()
    assert loaded.linear_mcp is True and loaded.supabase_mcp is True
    render = (root / "render.yaml").read_text()
    for key in ("AEDROVA_LINEAR_MCP", "AEDROVA_SUPABASE_MCP"):
        assert render.count("- key: " + key + '\n        value: "false"') == 2
        assert key + "=false" in (root / "deploy/dots.env.example").read_text()
