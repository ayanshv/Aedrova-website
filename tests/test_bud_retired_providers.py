"""Instagram and TikTok are retired: no catalog entry, no OAuth app, no stored grants."""

from uuid import uuid4

import pytest
from sqlalchemy import text
from test_dots import system as dot_system  # noqa: F401

from aedrova_site.bud_connections import BudConnections
from aedrova_site.bud_oauth import PROVIDERS
from aedrova_site.bud_providers import CATALOG, RETIRED
from aedrova_site.store import Denied


@pytest.fixture
def system(dot_system):  # noqa: F811
    return dot_system


def test_catalog_has_no_retired_providers():
    assert RETIRED == {"instagram", "tiktok"}
    assert not RETIRED & set(CATALOG)
    assert not RETIRED & set(PROVIDERS)


def test_startup_deletes_retired_grants(system):
    dots, dot, user = system
    BudConnections(dots).close()
    with dots.store.tx() as db:
        for provider in ("tiktok", "figma"):
            db.execute(
                text(
                    "INSERT INTO bud_connections(id,dot,workspace,user_id,provider,resource,"
                    "dot_version,secret,expires) VALUES(:i,:d,:w,:u,:p,'resource1',1,'x',:e)"
                ),
                dict(
                    i=str(uuid4()),
                    d=dot["id"],
                    w=dot["workspace_id"],
                    u=user,
                    p=provider,
                    e=2**40,
                ),
            )
    BudConnections(dots).close()
    with dots.store.tx() as db:
        count = lambda p: db.execute(  # noqa: E731
            text("SELECT COUNT(*) FROM bud_connections WHERE provider=:p"), {"p": p}
        ).scalar()
        assert count("tiktok") == 0
        assert count("figma") == 1


def test_connect_retired_provider_denied(system):
    dots, dot, _ = system
    service = BudConnections(dots)
    try:
        with pytest.raises(Denied):
            service.connect(
                "session",
                dot["workspace_id"],
                dot["id"],
                "instagram",
                "123456789",
                "private-fixture-token",
                24,
            )
    finally:
        service.close()
