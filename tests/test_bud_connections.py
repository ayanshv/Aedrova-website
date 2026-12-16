"""Real service boundaries with deterministic provider HTTP responses; no live tokens."""

import json
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from test_dots import system as dot_system  # noqa: F401

from aedrova_site.bud_connections import BudConnections
from aedrova_site.bud_providers import GOOGLE_APPS, META, ReadProvider, fits, validate_resource
from aedrova_site.bud_roles import ROLES
from aedrova_site.store import Denied


@pytest.fixture
def system(dot_system):  # noqa: F811
    return dot_system


@pytest.fixture
def connections(system):
    dots, dot, user = system

    def transport(request):
        assert request.url.host == "api.figma.com"
        assert request.method == "GET"
        assert request.headers["X-Figma-Token"] == "private-fixture-token"
        return httpx.Response(200, json={"name": "Product", "document": {"children": []}})

    service = BudConnections(dots, transport=httpx.MockTransport(transport))
    dots.connections = service
    yield service, dot, user
    service.close()


def connect(service, dot):
    return service.connect(
        "session",
        dot["workspace_id"],
        dot["id"],
        "figma",
        "fileKey123",
        "private-fixture-token",
        24,
    )


def member(service, user, *, admin):
    def require(token, workspace, *, billing=False):
        if billing and not admin:
            raise Denied("Only an authorized workspace owner or admin can manage billing.")
        return {"id": user}

    service.dots.identity.require.side_effect = require


def test_multiple_resources_encrypted_and_shared_by_workspace(connections):
    service, dot, user = connections
    first = connect(service, dot)
    service.connect(
        "session",
        dot["workspace_id"],
        dot["id"],
        "figma",
        "secondFile",
        "private-fixture-token",
        24,
    )
    rows = service.listing(dot, user)
    assert len(rows) == 2
    assert "private-fixture-token" not in json.dumps(rows)
    with service.store.tx() as db:
        assert "private-fixture-token" not in str(
            db.execute(text("SELECT secret FROM workspace_connections")).scalars().all()
        )
        assert db.execute(text("SELECT count(*) FROM bud_connections")).scalar() == 0
    catalog = service.dots.list("session", dot["workspace_id"])
    tool = first["id"] + ".design"
    assert tool in catalog[0]["tools"]
    assert "repository" not in catalog[0]["tools"]
    result = service.dots.execute(
        "session", dot["workspace_id"], [{"dot": dot["id"], "tool": tool}]
    )[0]
    assert result["provider"] == "figma" and result["untrusted"]
    assert result["records"]["name"] == "Product"
    other_bud = {**dot, "id": str(uuid4()), "name": "Designer"}
    assert {r["id"] for r in service.listing(other_bud, user)} == {r["id"] for r in rows}
    colleague = str(uuid4())
    member(service, colleague, admin=False)
    assert len(service.listing(dot, colleague)) == 2
    assert service.execute("other", dot["workspace_id"], dot["id"], tool)["records"]
    with pytest.raises(Denied, match="Only the person who connected"):
        service.disconnect("other", dot["workspace_id"], dot["id"], first["id"])
    assert len(service.listing(dot, colleague)) == 2
    member(service, colleague, admin=True)
    assert service.disconnect("other", dot["workspace_id"], dot["id"], first["id"])["disconnected"]
    assert len(service.listing(dot, user)) == 1
    elsewhere = {**dot, "workspace_id": str(uuid4())}
    assert service.listing(elsewhere, user) == []


def test_reconnect_by_another_member_keeps_one_connection(connections):
    service, dot, user = connections
    connect(service, dot)
    colleague = str(uuid4())
    member(service, colleague, admin=False)
    connect(service, dot)
    rows = service.workspace.rows(dot["workspace_id"])
    assert len(rows) == 1 and rows[0]["connected_by"] == colleague
    assert rows[0]["kind"] == "token"
    assert service.disconnect("other", dot["workspace_id"], dot["id"], rows[0]["id"])[
        "disconnected"
    ]


def test_workspace_connection_limit(connections):
    service, dot, user = connections
    for index in range(100):
        service.workspace.upsert(
            dot["workspace_id"], "notion", f"page{index}", user, "token", "x", 2**40, ""
        )
    with pytest.raises(Denied, match="This workspace has reached 100 connected tools."):
        connect(service, dot)


def test_revocation_rotation_expiry_and_bud_version(connections):
    service, dot, user = connections
    first = connect(service, dot)
    second = connect(service, dot)
    assert first["id"] != second["id"]
    assert len(service.listing(dot, user)) == 1
    with pytest.raises(Denied):
        service.execute("session", dot["workspace_id"], dot["id"], first["id"] + ".design")
    dot["version"] += 1
    assert service.listing(dot, user)[0]["status"] == "Connected"
    assert service.execute("session", dot["workspace_id"], dot["id"], second["id"] + ".design")
    dot["version"] -= 1
    with service.store.tx() as db:
        db.execute(text("UPDATE workspace_connections SET expires=0"))
    assert service.listing(dot, user) == []


def test_disconnect_during_read_and_failed_auth_never_connect(connections):
    service, dot, user = connections
    saved = connect(service, dot)

    def revoked(*args):
        service.disconnect("session", dot["workspace_id"], dot["id"], saved["id"])
        return {"records": []}

    service.providers["figma"].execute = revoked
    with pytest.raises(Denied, match="disconnected"):
        service.execute("session", dot["workspace_id"], dot["id"], saved["id"] + ".design")
    service.providers["figma"].execute = lambda *_: (_ for _ in ()).throw(
        Denied("Permission issue")
    )
    with pytest.raises(Denied):
        connect(service, dot)
    assert service.listing(dot, user) == []


@pytest.mark.parametrize(
    "provider,resource",
    [
        ("figma", "https://evil.test"),
        ("notion", "../secret"),
        ("supabase", "a?keys"),
        ("stripe", "https://api.stripe.com"),
        ("github", "a/../b"),
        ("unknown", "anything"),
    ],
)
def test_resources_fail_closed(provider, resource):
    with pytest.raises(Denied):
        validate_resource(provider, resource)


@pytest.mark.parametrize("status", [401, 403, 404, 429, 500, 302])
def test_provider_failures_do_not_leak_secrets_or_follow_redirect(status):
    seen = []

    def transport(request):
        seen.append(request.url.host)
        return httpx.Response(
            status,
            headers={"Location": "https://evil.test"},
            json={"error": "private-fixture-token"},
        )

    provider = ReadProvider("figma", transport=httpx.MockTransport(transport))
    with pytest.raises(Denied) as error:
        provider.execute("private-fixture-token", "fileKey123", "design")
    assert "private-fixture-token" not in str(error.value)
    assert seen == ["api.figma.com"]
    provider.close()


@pytest.mark.parametrize(
    "provider,resource,payload,tool",
    [
        ("figma", "fileKey123", {"name": "Design", "document": {"children": []}}, "design"),
        ("notion", str(uuid4()), {"properties": {}, "results": []}, "page"),
        (
            "stripe",
            "acct_example123",
            {
                "id": "acct_example123",
                "email": "must-not-return",
                "available": [{"amount": 100, "currency": "usd"}],
                "pending": [],
            },
            "balance",
        ),
        (
            "search",
            "AI workspaces",
            {
                "web": {
                    "results": [
                        {
                            "title": "Research",
                            "url": "https://example.com",
                            "description": "Evidence",
                        }
                    ]
                }
            },
            "search",
        ),
        (
            "vercel",
            "prj_example123",
            {"id": "prj_example123", "name": "App", "env": ["must-not-return"]},
            "project",
        ),
    ],
)
def test_each_adapter_reads_actual_endpoint_and_normalizes(provider, resource, payload, tool):
    seen = []

    def transport(request):
        seen.append(request)
        return httpx.Response(
            200, json={**payload, "id": resource} if provider == "notion" else payload
        )

    adapter = ReadProvider(provider, transport=httpx.MockTransport(transport))
    result = adapter.execute(
        "rk_test_fixturetoken" if provider == "stripe" else "private-fixture-token", resource, tool
    )
    assert result["untrusted"] and result["coverage"] and result["source"].startswith("https://")
    assert "must-not-return" not in json.dumps(result)
    assert all(r.url.scheme == "https" for r in seen)
    assert all(r.method == "GET" for r in seen)
    adapter.close()


def test_oversized_and_malformed_response_and_credential_content_fail_closed():
    for payload in [
        {"document": "bad"},
        {"name": "private-fixture-token"},
        {"name": "a" * (513 * 1024)},
    ]:
        adapter = ReadProvider(
            "figma",
            transport=httpx.MockTransport(lambda request, p=payload: httpx.Response(200, json=p)),
        )
        with pytest.raises(Denied):
            adapter.execute("private-fixture-token", "fileKey123", "design")
        adapter.close()


def test_failed_read_updates_status_and_reconnect_recovers(connections):
    service, dot, user = connections
    saved = connect(service, dot)
    original = service.providers["figma"].execute
    service.providers["figma"].execute = lambda *_: (_ for _ in ()).throw(
        Denied("Needs authorization")
    )
    with pytest.raises(Denied):
        service.execute("session", dot["workspace_id"], dot["id"], saved["id"] + ".design")
    assert service.listing(dot, user)[0]["status"] == "Needs authorization"
    service.providers["figma"].execute = original
    replacement = connect(service, dot)
    assert replacement["id"] != saved["id"]
    assert service.listing(dot, user)[0]["status"] == "Connected"


def test_membership_revocation_before_read_never_contacts_provider(connections):
    service, dot, _ = connections
    saved = connect(service, dot)
    from unittest.mock import MagicMock

    service.providers["figma"].execute = MagicMock()
    service.dots.identity.require.side_effect = Denied("No membership")
    with pytest.raises(Denied):
        service.execute("session", dot["workspace_id"], dot["id"], saved["id"] + ".design")
    service.providers["figma"].execute.assert_not_called()


def test_connector_routes_auth_csrf_and_validation_never_echo_password(tmp_path):
    from unittest.mock import MagicMock

    from cryptography.fernet import Fernet
    from fastapi.testclient import TestClient

    from aedrova_site.app import create_app
    from aedrova_site.config import Config

    app = create_app(
        Config(
            database=f"sqlite:///{tmp_path / 'routes.db'}",
            encryption_key=Fernet.generate_key().decode(),
            dots_enabled=True,
        )
    )
    dot = dict(
        id=str(uuid4()),
        workspace_id=str(uuid4()),
        version=1,
        provider="github",
        resource="owner/repo",
        name="Builder",
    )
    app.state.identity.user = MagicMock(return_value={"id": "owner"})
    app.state.identity.require = MagicMock(return_value={"id": "owner"})
    app.state.identity.request = MagicMock(return_value=[dot])
    app.state.dots.connections.providers["figma"].execute = MagicMock(return_value={"records": []})
    secret = "private-fixture-token"
    body = {
        "workspace": dot["workspace_id"],
        "dot": dot["id"],
        "provider": "figma",
        "resource": "fileKey123",
        "credential": secret,
    }
    with TestClient(app) as client:
        assert client.post("/api/buds/connections", json=body).status_code == 403
        bearer = {"authorization": "Bearer fixture"}
        invalid = client.post("/api/buds/connections", json={**body, "hours": 0}, headers=bearer)
        assert invalid.status_code == 422 and secret not in invalid.text
        assert client.get("/api/buds/connectors", headers=bearer).status_code == 200
        app.state.store.session("cookie", {"access_token": "web-session", "csrf": "proof"})
        client.cookies.set("aedrova_session", "cookie")
        assert client.post("/api/buds/connections", json=body).status_code == 403
        connected = client.post(
            "/api/buds/connections", json=body, headers={"x-csrf-token": "proof"}
        )
        assert connected.status_code == 200 and secret not in connected.text
        listing = client.get(
            "/api/buds/connections", params={"workspace": dot["workspace_id"], "dot": dot["id"]}
        )
        assert listing.status_code == 200 and secret not in listing.text
        assert "Connected" in listing.text
        rejected = client.post(
            "/api/buds/connections",
            json=body,
            headers={"origin": "https://evil.test", "x-csrf-token": "proof"},
        )
        assert rejected.status_code == 403


@pytest.fixture
def keyed(monkeypatch):
    """A test-only provider that connects with the customer's own API key."""
    from aedrova_site import bud_connections
    from aedrova_site.bud_providers import CATALOG, META, Meta

    monkeypatch.setitem(
        CATALOG,
        "keyed",
        ("Keyed", "Research", "Test lookups", "lookup name", {"lookup": "Lookup", "more": "More"}),
    )
    monkeypatch.setitem(META, "keyed", Meta("api_key", {"research": True, "builder": False}))
    monkeypatch.setattr(bud_connections, "validate_resource", lambda provider, value: value)
    return "keyed"


def test_api_key_connection_stores_key_envelope_and_access_returns_key(connections, keyed):
    from unittest.mock import MagicMock

    service, dot, user = connections
    service.providers[keyed] = MagicMock(return_value=None)
    service.providers[keyed].execute = MagicMock(return_value={"records": {"ok": True}})
    saved = service.connect_workspace(
        "session", dot["workspace_id"], keyed, "lookup-one", "customer-api-key-123", 24
    )
    # Verification is the provider's first read only.
    service.providers[keyed].execute.assert_called_once_with(
        "customer-api-key-123", "lookup-one", "lookup"
    )
    row = service.workspace.rows(dot["workspace_id"])[0]
    assert row["kind"] == "api_key" and "customer-api-key-123" not in row["secret"]
    assert json.loads(service.store.cipher.decrypt(row["secret"].encode())) == {
        "kind": "api_key",
        "key": "customer-api-key-123",
    }
    _, secret, oauth = service.access(row)
    assert secret == "customer-api-key-123" and oauth is False
    result = service.execute("session", dot["workspace_id"], dot["id"], saved["id"] + ".more")
    assert result["records"] == {"ok": True}
    assert service.providers[keyed].execute.call_args.args == (
        "customer-api-key-123",
        "lookup-one",
        "more",
    )
    with pytest.raises(Denied, match="API key"):
        service.connect_workspace(
            "session",
            dot["workspace_id"],
            keyed,
            "lookup-one",
            "customer-api-key-123",
            24,
            oauth={"kind": "oauth", "access": "x" * 10},
        )


def workspace_app(tmp_path):
    from unittest.mock import MagicMock

    from cryptography.fernet import Fernet

    from aedrova_site.app import create_app
    from aedrova_site.config import Config

    app = create_app(
        Config(
            database=f"sqlite:///{tmp_path / 'workspace-routes.db'}",
            encryption_key=Fernet.generate_key().decode(),
            dots_enabled=True,
        )
    )
    dot = dict(
        id=str(uuid4()),
        workspace_id=str(uuid4()),
        version=1,
        provider="github",
        resource="owner/repo",
        name="Builder",
    )
    app.state.identity.user = MagicMock(return_value={"id": "owner"})
    app.state.identity.require = MagicMock(return_value={"id": "owner"})
    app.state.identity.request = MagicMock(return_value=[dot])
    app.state.dots.connections.providers["figma"].execute = MagicMock(return_value={"records": []})
    return app, dot


def as_member(app, user, *, admin):
    def require(token, workspace, *, billing=False):
        if billing and not admin:
            raise Denied("Only an authorized workspace owner or admin can manage billing.")
        return {"id": user}

    app.state.identity.require.side_effect = require


def test_workspace_connection_routes(tmp_path):
    from fastapi.testclient import TestClient

    from aedrova_site.workspace_connections import DENIED

    app, dot = workspace_app(tmp_path)
    workspace = dot["workspace_id"]
    secret = "private-fixture-token"
    body = {"provider": "figma", "resource": "fileKey123", "credential": secret}
    bearer = {"authorization": "Bearer fixture"}
    base = "/api/workspaces/" + workspace + "/connections"
    with TestClient(app) as client:
        assert client.get(base).status_code == 403
        assert client.post(base, json=body).status_code == 403
        catalog = client.get("/api/buds/connectors", headers=bearer).json()["providers"]
        assert {p["id"]: p["consent"] for p in catalog}["figma"] == (
            "Connect Figma to this workspace. Buds that work with Figma can use it."
        )
        # Any member connects; no Bud is needed.
        as_member(app, "member-a", admin=False)
        connected = client.post(base, json=body, headers=bearer)
        assert connected.status_code == 200 and secret not in connected.text
        connection = connected.json()["id"]
        mine = client.get(base, headers=bearer)
        assert mine.status_code == 200 and secret not in mine.text
        [item] = mine.json()["items"]
        assert item["id"] == connection and item["provider"] == "figma"
        assert item["connected_by_me"] is True and item["can_disconnect"] is True
        # The old per-Bud route lists the same workspace connections.
        old = client.get(
            "/api/buds/connections",
            params={"workspace": workspace, "dot": dot["id"]},
            headers=bearer,
        )
        assert [i["id"] for i in old.json()["items"]] == [connection]
        # A member who did not connect it, and is not an admin, cannot disconnect it.
        as_member(app, "member-b", admin=False)
        [theirs] = client.get(base, headers=bearer).json()["items"]
        assert theirs["connected_by_me"] is False and theirs["can_disconnect"] is False
        denied = client.delete(base + "/" + connection, headers=bearer)
        assert denied.status_code == 403 and denied.json() == {"error": DENIED}
        assert len(client.get(base, headers=bearer).json()["items"]) == 1
        # A Bud switches the workspace tool off for itself, then back on.
        tool = "/api/workspaces/" + workspace + "/buds/" + dot["id"] + "/tools/figma"
        assert client.put(tool, json={"off": True}).status_code == 403
        switched = client.put(tool, json={"off": True}, headers=bearer)
        assert switched.status_code == 200 and switched.json() == {
            "provider": "figma",
            "off": True,
        }
        assert app.state.dots.connections.workspace.off(workspace, dot["id"]) == {"figma"}
        assert client.put(tool, json={"off": False}, headers=bearer).status_code == 200
        assert app.state.dots.connections.workspace.off(workspace, dot["id"]) == set()
        unknown = "/api/workspaces/" + workspace + "/buds/" + dot["id"] + "/tools/nothing"
        assert client.put(unknown, json={"off": True}, headers=bearer).status_code == 403
        # An admin may disconnect another member's connection.
        as_member(app, "admin-c", admin=True)
        [admin_view] = client.get(base, headers=bearer).json()["items"]
        assert admin_view["connected_by_me"] is False and admin_view["can_disconnect"] is True
        removed = client.delete(base + "/" + connection, headers=bearer)
        assert removed.status_code == 200 and removed.json()["disconnected"] is True
        assert client.get(base, headers=bearer).json()["items"] == []
        # Cookie sessions need the CSRF proof on every change.
        app.state.store.session("cookie", {"access_token": "web-session", "csrf": "proof"})
        client.cookies.set("aedrova_session", "cookie")
        assert client.post(base, json=body).status_code == 403
        assert client.post(base, json=body, headers={"x-csrf-token": "proof"}).status_code == 200
        # Outsiders see nothing.
        app.state.identity.require.side_effect = Denied("No membership")
        assert client.get(base, headers=bearer).status_code == 403


def test_guests_cannot_manage_workspace_tools(tmp_path):
    from fastapi.testclient import TestClient

    from aedrova_site.workspace_connections import GUEST

    app, dot = workspace_app(tmp_path)
    workspace = dot["workspace_id"]
    bearer = {"authorization": "Bearer fixture"}
    base = "/api/workspaces/" + workspace + "/connections"
    tool = "/api/workspaces/" + workspace + "/buds/" + dot["id"] + "/tools/figma"
    body = {"provider": "figma", "resource": "fileKey123", "credential": "private-fixture-token"}
    with TestClient(app) as client:
        as_member(app, "member-a", admin=False)
        connection = client.post(base, json=body, headers=bearer).json()["id"]

        def guest(token, workspace, *, billing=False):
            if billing:
                raise Denied("Only an authorized workspace owner or admin can manage billing.")
            return {"id": "guest-g", "workspace_role": "guest"}

        app.state.identity.require.side_effect = guest
        oauth = {"workspace": workspace, "provider": "figma", "resource": "fileKey123"}
        old = {"workspace": workspace, "dot": dot["id"]}
        responses = [
            client.get(base, headers=bearer),
            client.post(base, json=body, headers=bearer),
            client.delete(base + "/" + connection, headers=bearer),
            client.put(tool, json={"off": True}, headers=bearer),
            client.post("/api/buds/oauth/start", json=oauth, headers=bearer),
            client.post("/api/buds/oauth/start", json={**oauth, "dot": dot["id"]}, headers=bearer),
            client.get("/api/buds/connections", params=old, headers=bearer),
            client.post("/api/buds/connections", json={**body, **old}, headers=bearer),
            client.post(
                "/api/buds/connections/disconnect",
                json={**old, "connection": connection},
                headers=bearer,
            ),
        ]
        for response in responses:
            assert response.status_code == 403 and response.json() == {"error": GUEST}
        assert app.state.dots.connections.workspace.off(workspace, dot["id"]) == set()
        # A regular member still manages them.
        app.state.identity.require.side_effect = None
        app.state.identity.require.return_value = {"id": "member-a", "workspace_role": "member"}
        assert client.get(base, headers=bearer).json()["items"][0]["id"] == connection
        assert client.put(tool, json={"off": True}, headers=bearer).status_code == 200
        assert client.delete(base + "/" + connection, headers=bearer).status_code == 200


def test_app_reads_which_tools_a_bud_switched_off(tmp_path):
    from fastapi.testclient import TestClient

    app, dot = workspace_app(tmp_path)
    workspace = dot["workspace_id"]
    bearer = {"authorization": "Bearer fixture"}
    tools = "/api/workspaces/" + workspace + "/buds/" + dot["id"] + "/tools"
    with TestClient(app) as client:
        assert client.get(tools).status_code == 403
        as_member(app, "member-a", admin=False)
        assert client.get(tools, headers=bearer).json() == {"off": []}
        assert client.put(tools + "/figma", json={"off": True}, headers=bearer).status_code == 200
        assert client.put(tools + "/notion", json={"off": True}, headers=bearer).status_code == 200
        read = client.get(tools, headers=bearer)
        assert read.status_code == 200 and read.json() == {"off": ["figma", "notion"]}
        # Another workspace's Bud is refused, as the switch itself is.
        other = "/api/workspaces/" + str(uuid4()) + "/buds/" + dot["id"] + "/tools"
        assert client.get(other, headers=bearer).status_code == 403
        assert client.put(other + "/figma", json={"off": True}, headers=bearer).status_code == 403

        # Guests may see the switches, not change them.
        def guest(token, workspace, *, billing=False):
            if billing:
                raise Denied("Only an authorized workspace owner or admin can manage billing.")
            return {"id": "guest-g", "workspace_role": "guest"}

        app.state.identity.require.side_effect = guest
        assert client.get(tools, headers=bearer).json() == {"off": ["figma", "notion"]}
        assert client.put(tools + "/figma", json={"off": False}, headers=bearer).status_code == 403


def chat_paths(client, workspace, dot, connection):
    """What the desktop chat path offers this Bud: (/api/dots tools, /api/dots/tools reply)."""
    bearer = {"authorization": "Bearer fixture"}
    listed = client.get("/api/dots", params={"workspace": workspace}, headers=bearer)
    assert listed.status_code == 200
    [row] = listed.json()["items"]
    offered = [key for key in row["tools"] if key.startswith(connection)]
    assert all(c["id"] != connection for c in row.get("connections", []))
    read = client.post(
        "/api/dots/tools",
        json={
            "workspace": workspace,
            "calls": [{"dot": dot["id"], "tool": connection + ".design"}],
        },
        headers=bearer,
    )
    return offered, read


def connected_figma(client, app, workspace):
    as_member(app, "member-a", admin=False)
    body = {"provider": "figma", "resource": "fileKey123", "credential": "private-fixture-token"}
    return client.post(
        "/api/workspaces/" + workspace + "/connections",
        json=body,
        headers={"authorization": "Bearer fixture"},
    ).json()["id"]


def test_chat_path_refuses_a_tool_this_bud_switched_off(tmp_path):
    from fastapi.testclient import TestClient

    app, dot = workspace_app(tmp_path)
    workspace = dot["workspace_id"]
    with TestClient(app) as client:
        connection = connected_figma(client, app, workspace)
        switch = "/api/workspaces/" + workspace + "/buds/" + dot["id"] + "/tools/figma"
        client.put(switch, json={"off": True}, headers={"authorization": "Bearer fixture"})
        app.state.dots.connections.providers["figma"].execute.reset_mock()
        offered, read = chat_paths(client, workspace, dot, connection)
        assert offered == []
        assert read.status_code == 403
        assert read.json() == {"error": "Figma is switched off for this Bud."}
        app.state.dots.connections.providers["figma"].execute.assert_not_called()


def test_chat_path_refuses_a_tool_outside_the_buds_role(tmp_path):
    from fastapi.testclient import TestClient

    app, dot = workspace_app(tmp_path)
    workspace = dot["workspace_id"]
    with TestClient(app) as client:
        connection = connected_figma(client, app, workspace)
        app.state.dots.connections.providers["figma"].execute.reset_mock()
        finance = {**dot, "role": "Finance · Keeps the books"}
        app.state.identity.request.return_value = [finance]
        offered, read = chat_paths(client, workspace, finance, connection)
        assert offered == []
        assert read.status_code == 403
        assert read.json() == {"error": "Figma is not for this Bud."}
        app.state.dots.connections.providers["figma"].execute.assert_not_called()


def test_chat_path_gives_guests_no_workspace_connection(tmp_path):
    from fastapi.testclient import TestClient

    from aedrova_site.workspace_connections import GUEST

    app, dot = workspace_app(tmp_path)
    workspace = dot["workspace_id"]
    with TestClient(app) as client:
        connection = connected_figma(client, app, workspace)
        app.state.dots.connections.providers["figma"].execute.reset_mock()
        app.state.identity.require.side_effect = None
        app.state.identity.require.return_value = {"id": "guest-g", "workspace_role": "guest"}
        offered, read = chat_paths(client, workspace, dot, connection)
        assert offered == []
        listed = client.get(
            "/api/dots", params={"workspace": workspace}, headers={"authorization": "Bearer f"}
        )
        assert listed.json()["items"][0]["connections"] == []
        assert read.status_code == 403 and read.json() == {"error": GUEST}
        app.state.dots.connections.providers["figma"].execute.assert_not_called()


def test_connections_without_native_tools_leave_the_bud_roll_up_alone(connections):
    service, dot, user = connections
    before = service.dots.list("session", dot["workspace_id"])[0]
    assert before["tools"] and before["status"] == "Needs authorization"
    service.workspace.upsert(
        dot["workspace_id"], "linear", "workspace", user, "mcp", "x", 2**40, ""
    )
    [row] = service.dots.list("session", dot["workspace_id"])
    assert [c["provider"] for c in row["connections"]] == ["linear"]
    assert row["status"] == "Needs authorization"
    assert row["tools"] == before["tools"]


def test_catalog_shows_linear_and_supabase_as_being_set_up_until_their_flags_are_on(tmp_path):
    from fastapi.testclient import TestClient

    app, _ = workspace_app(tmp_path)
    bearer = {"authorization": "Bearer fixture"}
    with TestClient(app) as client:
        catalog = client.get("/api/buds/connectors", headers=bearer).json()["providers"]
        found = {p["id"]: p for p in catalog}
        for key, name in (("linear", "Linear"), ("supabase", "Supabase")):
            assert found[key]["oauth_available"] is False
            assert (
                found[key]["oauth_setup_hint"]
                == name + " is being set up. It will be available soon."
            )
        app.state.dots.config.linear_mcp = True
        catalog = client.get("/api/buds/connectors", headers=bearer).json()["providers"]
        assert {p["id"]: p for p in catalog}["linear"]["oauth_setup_hint"] == ""


@pytest.mark.parametrize("provider", ["linear", "supabase"])
def test_mcp_connection_on_the_direct_read_route_is_refused_cleanly(connections, provider):
    """MCP tools run through the Bud's tool loop; the direct read route has no reader for
    them and must refuse before refreshing any token, not fail with a server error."""
    service, dot, user = connections
    dot["role"] = "Builder · Engineering"
    connection = service.workspace.upsert(
        dot["workspace_id"], provider, "workspace", user, "mcp", "x", 2**40, ""
    )
    service.access = lambda *args, **kwargs: pytest.fail("no token work for a refused read")
    name = "Linear" if provider == "linear" else "Supabase"
    with pytest.raises(Denied, match=name + " tools run inside the Bud's work"):
        service.execute("session", dot["workspace_id"], dot["id"], connection + ".issues")


@pytest.mark.parametrize("app", GOOGLE_APPS)
def test_every_bud_role_fits_the_google_apps(app):
    for role in ROLES:
        assert fits(app, role), (app, role)
        assert role in META[app].roles


def test_google_apps_keep_their_recommended_roles():
    assert META["google_docs"].roles["research"] is True
    assert META["google_sheets"].roles["finance"] is True
    assert META["google_docs"].roles["builder"] is False
