"""One connection per workspace, shared by its Buds; per-Bud grants migrate into it."""

import time
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text

from aedrova_site.bud_connections import SCHEMA as BUD_SCHEMA
from aedrova_site.store import Denied, Store
from aedrova_site.workspace_connections import WorkspaceConnections

DENIED = "Only the person who connected this tool or a workspace admin can disconnect it."


@pytest.fixture
def store(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'ws.db'}", Fernet.generate_key().decode())
    yield store
    store.engine.dispose()


@pytest.fixture
def service(store):
    return WorkspaceConnections(store)


def later(hours=1):
    return int(time.time()) + hours * 3600


def test_upsert_same_resource_twice_keeps_one_row(service):
    ws = str(uuid4())
    first = service.upsert(ws, "github", "acme/app", "ana", "oauth", "secret-1", later(), "repo")
    second = service.upsert(ws, "github", "acme/app", "ben", "oauth", "secret-2", later(2), "")
    rows = service.rows(ws)
    assert len(rows) == 1
    assert rows[0]["id"] == second != first
    assert rows[0]["connected_by"] == "ben"
    assert rows[0]["secret"] == "secret-2"
    assert rows[0]["workspace"] == ws and rows[0]["kind"] == "oauth"
    assert rows[0]["status"] == "Connected"
    assert "dot_version" not in rows[0]
    assert service.rows(str(uuid4())) == []


def test_rows_prune_expired_unless_asked_to_keep(service):
    ws = str(uuid4())
    service.upsert(ws, "figma", "fileKey123", "ana", "token", "s", int(time.time()) - 5, "")
    assert len(service.rows(ws, prune=False)) == 1
    assert service.rows(ws) == []
    assert service.rows(ws, prune=False) == []


def test_remove_by_connector_or_admin_only(service):
    ws = str(uuid4())
    connection = service.upsert(ws, "notion", "page1", "ana", "oauth", "s", later(), "")
    with pytest.raises(Denied) as error:
        service.remove(ws, connection, "carl", is_admin=False)
    assert str(error.value) == DENIED
    assert len(service.rows(ws)) == 1
    service.remove(ws, connection, "dana", is_admin=True)
    assert service.rows(ws) == []
    again = service.upsert(ws, "notion", "page1", "ana", "oauth", "s", later(), "")
    with pytest.raises(Denied):
        service.remove(str(uuid4()), again, "ana", is_admin=True)
    service.remove(ws, again, "ana", is_admin=False)
    assert service.rows(ws) == []


def insert_bud_grant(db, ws, dot, user, provider, resource, secret, expires):
    db.execute(
        text(
            "INSERT INTO bud_connections(id,dot,workspace,user_id,provider,resource,"
            "dot_version,secret,expires,scopes) VALUES(:i,:d,:w,:u,:p,:r,1,:s,:e,'')"
        ),
        dict(i=str(uuid4()), d=dot, w=ws, u=user, p=provider, r=resource, s=secret, e=expires),
    )


def test_migration_collapses_per_bud_grants(store):
    ws = str(uuid4())
    with store.tx() as db:
        db.execute(text(BUD_SCHEMA))
        insert_bud_grant(db, ws, "bud-a", "ana", "github", "acme/app", "older", later(1))
        insert_bud_grant(db, ws, "bud-b", "ben", "github", "acme/app", "newer", later(5))
        insert_bud_grant(db, ws, "bud-a", "ana", "tiktok", "acct", "gone", later(5))
        insert_bud_grant(db, ws, "bud-a", "ana", "figma", "file1", "lapsed", 5)
    service = WorkspaceConnections(store)
    rows = service.rows(ws)
    assert [(r["provider"], r["secret"], r["connected_by"]) for r in rows] == [
        ("github", "newer", "ben")
    ]
    with store.tx() as db:
        assert service.migrate_from_bud_connections(db) == 0
        assert db.execute(text("SELECT count(*) FROM bud_connections")).scalar() == 4
    # Startup migrates once: a connection removed later is not brought back.
    service.remove(ws, rows[0]["id"], "ben", is_admin=False)
    assert WorkspaceConnections(store).rows(ws) == []


def test_startup_deletes_retired_workspace_connections(store, service):
    ws = str(uuid4())
    with store.tx() as db:
        for provider in ("tiktok", "instagram", "figma"):
            db.execute(
                text(
                    "INSERT INTO workspace_connections(id,workspace,provider,resource,"
                    "connected_by,kind,secret,expires) VALUES(:i,:w,:p,'r1','ana','token','x',:e)"
                ),
                dict(i=str(uuid4()), w=ws, p=provider, e=later()),
            )
    WorkspaceConnections(store)
    assert [r["provider"] for r in service.rows(ws)] == ["figma"]


def test_tool_off_per_bud(service):
    ws = str(uuid4())
    service.set_off(ws, "bud-a", "notion", True)
    service.set_off(ws, "bud-a", "notion", True)
    assert service.off(ws, "bud-a") == {"notion"}
    assert service.off(ws, "bud-b") == set()
    assert service.off(str(uuid4()), "bud-a") == set()
    service.set_off(ws, "bud-a", "notion", False)
    assert service.off(ws, "bud-a") == set()
