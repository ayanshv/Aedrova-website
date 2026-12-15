"""Tool registry: which connected apps a Bud can really use, and why the rest are blocked."""

import json
import time
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from test_dots import system as dot_system  # noqa: F401

from aedrova_site import bud_tools
from aedrova_site.bud_connections import BudConnections
from aedrova_site.bud_providers import CATALOG
from aedrova_site.bud_tools import registry
from aedrova_site.bud_tools.registry import Tool, register, tools, toolset, validate
from aedrova_site.store import Denied


@pytest.fixture
def system(dot_system):  # noqa: F811
    return dot_system


@pytest.fixture
def connections(system):
    dots, dot, user = system

    def transport(request):
        assert request.url.host == "api.figma.com"
        return httpx.Response(200, json={"name": "Product", "document": {"children": []}})

    service = BudConnections(dots, transport=httpx.MockTransport(transport))
    dots.connections = service
    dot["role"] = "Product · Plan the next release"  # fits Figma, GitHub, Notion and search
    yield service, dot, user
    service.close()


@pytest.fixture
def isolated(monkeypatch):
    """Register test-only tools without leaking them into the module registry.

    Test write tools use Figma as an ungated stand-in provider, so Figma's real comment tool
    and its write flag are set aside here."""
    monkeypatch.setattr(
        registry, "_TOOLS", {k: v for k, v in registry._TOOLS.items() if k != "figma.comment"}
    )
    monkeypatch.setattr(
        registry, "WRITE_FLAGS", {k: v for k, v in registry.WRITE_FLAGS.items() if k != "figma"}
    )


def connect_figma(service, dot, resource="fileKey123"):
    return service.connect(
        "session", dot["workspace_id"], dot["id"], "figma", resource, "private-fixture-token", 24
    )


def write_tool(scopes=("file_content:write",)):
    return Tool(
        name="figma.add_comment",
        provider="figma",
        title="Add comment",
        description="Add a comment to the connected Figma file.",
        schema={
            "type": "object",
            "properties": {"message": {"type": "string", "maxLength": 500}},
            "required": ["message"],
        },
        effect="write",
        risk="consequential",
        scopes=frozenset(scopes),
        run=lambda client, token, resource, input, key: {"id": "c1"},
        verify=lambda client, token, resource, result: True,
        find=lambda client, token, resource, key: None,
    )


def set_scopes(service, value):
    with service.store.tx() as db:
        db.execute(text("UPDATE workspace_connections SET scopes=:s"), {"s": value})


def test_every_catalog_read_is_registered():
    names = {tool.name: tool for tool in tools()}
    for provider, entry in CATALOG.items():
        for read in entry[4]:
            tool = names[provider + ".read_" + read]
            assert tool.provider == provider
            assert tool.effect == "read" and tool.risk == "low"
            assert tool.scopes == frozenset()
            assert tool.title == entry[4][read]
            assert tool.verify is None and tool.find is None
    assert bud_tools.Tool is Tool


def test_every_tool_uses_one_call_contract(connections, isolated):
    service, dot, user = connections
    seen = []
    tool = write_tool()
    register(
        Tool(
            **{
                **tool.__dict__,
                "run": lambda client, token, resource, input, key: (
                    seen.append((token, resource, input, key)) or {"id": "c1"}
                ),
            }
        )
    )
    connect_figma(service, dot)
    set_scopes(service, "file_content:write")
    result = toolset(service, dot, user)
    outputs = {}
    for name, arguments in (("figma__read_design", {}), ("figma__add_comment", {"message": "Hi"})):
        tool, row = result.resolve(name, arguments)
        clean = validate(tool, arguments)
        grant, token, _ = service.access(row)
        with result.client() as client:
            outputs[name] = tool.run(client, token, grant["resource"], clean, "key-1")
    assert outputs["figma__read_design"]["records"]["name"] == "Product"
    assert outputs["figma__add_comment"] == {"id": "c1"}
    assert seen == [("private-fixture-token", "fileKey123", {"message": "Hi"}, "key-1")]


def test_unbound_read_tool_refuses_to_run():
    tool = next(t for t in tools() if t.name == "figma.read_design")
    with pytest.raises(Denied):
        tool.run(None, "token", "fileKey123", {}, "key-1")


def insert(service, dot, user, provider, resource, scopes=""):
    with service.store.tx() as db:
        db.execute(
            text(
                "INSERT INTO workspace_connections(id,workspace,provider,resource,"
                "connected_by,kind,secret,expires,scopes) VALUES(:i,:w,:p,:r,:u,'token',:s,:e,:sc)"
            ),
            {
                "i": str(uuid4()),
                "w": dot["workspace_id"],
                "u": user,
                "p": provider,
                "r": resource,
                "s": service.store.cipher.encrypt(b"private-fixture-token").decode(),
                "e": int(time.time()) + 3600,
                "sc": scopes,
            },
        )


def test_several_resources_of_one_provider_are_chosen_by_enum(connections):
    service, dot, user = connections
    insert(service, dot, user, "github", "owner/web")
    insert(service, dot, user, "github", "owner/api")
    result = toolset(service, dot, user)
    [function] = [f for f in result.functions() if f["name"] == "github__read_issues"]
    resource = function["parameters"]["properties"]["resource"]
    assert resource == {"type": "string", "enum": ["owner/api", "owner/web"]}
    assert "resource" in function["parameters"]["required"]
    assert len([f for f in result.functions() if f["name"] == "github__read_issues"]) == 1
    for choice in ("owner/web", "owner/api"):
        tool, row = result.resolve("github__read_issues", {"resource": choice})
        assert row["resource"] == choice
        assert validate(tool, {"resource": choice}) == {"resource": choice}
    for bad in ({"resource": "owner/other"}, {}, None):
        with pytest.raises(Denied):
            result.resolve("github__read_issues", bad)
    with pytest.raises(Denied):
        validate(tool, {"resource": "owner/other"})


def test_single_resource_needs_no_resource_property(connections):
    service, dot, user = connections
    insert(service, dot, user, "github", "owner/web")
    result = toolset(service, dot, user)
    [function] = [f for f in result.functions() if f["name"] == "github__read_issues"]
    assert "resource" not in function["parameters"]["properties"]
    tool, row = result.resolve("github__read_issues", {})
    assert row["resource"] == "owner/web"
    with pytest.raises(Denied):
        validate(tool, {"resource": "owner/web"})


def test_string_scopes_are_split_not_iterated(connections):
    service, dot, user = connections
    service.connect(
        "session",
        dot["workspace_id"],
        dot["id"],
        "figma",
        "fileKey123",
        "private-fixture-token",
        24,
        oauth={
            "kind": "oauth",
            "access": "private-fixture-token",
            "refresh": "",
            "token_expires": int(time.time()) + 3600,
            "scopes": "file_content:read,file_content:write",
        },
    )
    assert service.rows(dot, user)[0]["scopes"] == "file_content:read file_content:write"


def test_unconnected_provider_tools_are_blocked_with_fix(connections):
    service, dot, user = connections
    result = toolset(service, dot, user)
    assert result.available == []
    blocked = {b["name"]: b for b in result.blocked}
    assert blocked["notion.read_page"] == {
        "name": "notion.read_page",
        "provider": "notion",
        "reason": "not connected",
        "fix": "Connect Notion in workspace apps",
    }
    offered = [t for t in tools() if registry.offered(t, service.dots.config)]
    assert set(blocked) == {t.name for t in offered}
    assert "private-fixture-token" not in json.dumps(result.blocked)


def test_expired_connection_blocks(connections):
    service, dot, user = connections
    connect_figma(service, dot)
    with service.store.tx() as db:
        db.execute(text("UPDATE workspace_connections SET expires=:e"), {"e": int(time.time()) - 5})
    result = toolset(service, dot, user)
    blocked = {b["name"]: b for b in result.blocked}
    assert blocked["figma.read_design"]["reason"] == "expired"
    assert blocked["figma.read_design"]["fix"] == "Reconnect Figma in workspace apps"
    assert all(tool.provider != "figma" for tool, _ in result.available)


def test_changed_bud_settings_keep_the_workspace_connection(connections):
    service, dot, user = connections
    connect_figma(service, dot)
    changed = {**dot, "version": dot["version"] + 1}
    assert "figma.read_design" in {
        tool.name for tool, _ in toolset(service, changed, user).available
    }
    with service.store.tx() as db:
        db.execute(text("UPDATE workspace_connections SET status='Needs authorization'"))
    blocked = {b["name"]: b for b in toolset(service, dot, user).blocked}
    assert blocked["figma.read_design"]["reason"] == "needs authorization"
    assert blocked["figma.read_design"]["fix"] == "Reconnect Figma in workspace apps"


def test_write_tool_needs_scope(connections, isolated):
    service, dot, user = connections
    register(write_tool())
    connect_figma(service, dot)
    result = toolset(service, dot, user)
    blocked = {b["name"]: b for b in result.blocked}
    assert blocked["figma.add_comment"] == {
        "name": "figma.add_comment",
        "provider": "figma",
        "reason": "missing permission",
        "fix": "Reconnect Figma to allow actions",
    }
    assert "figma.read_design" in {tool.name for tool, _ in result.available}

    set_scopes(service, "file_content:read file_content:write")
    result = toolset(service, dot, user)
    available = {tool.name: row for tool, row in result.available}
    assert available["figma.add_comment"]["provider"] == "figma"
    assert "figma.add_comment" not in {b["name"] for b in result.blocked}


def test_functions_use_safe_names_and_resolve_back(connections, isolated):
    service, dot, user = connections
    register(write_tool())
    connect_figma(service, dot)
    set_scopes(service, "file_content:write")
    result = toolset(service, dot, user)
    functions = result.functions()
    by_name = {f["name"]: f for f in functions}
    assert set(by_name) == {"figma__read_design", "figma__add_comment"}
    comment = by_name["figma__add_comment"]
    assert comment["type"] == "function"
    assert comment["description"] == "Add a comment to the connected Figma file."
    assert comment["parameters"]["required"] == ["message"]
    for function in functions:
        assert function["name"].replace("_", "").isalnum() and "." not in function["name"]
    text_dump = json.dumps(functions) + json.dumps(
        [row for _, row in result.available], default=str
    )
    assert "private-fixture-token" not in text_dump
    tool, row = result.resolve("figma__add_comment")
    assert tool.name == "figma.add_comment" and row["resource"] == "fileKey123"
    with pytest.raises(Denied):
        result.resolve("notion__read_page")
    with pytest.raises(Denied):
        result.resolve("figma.add_comment")
    with result.client() as client:
        assert client.get("https://api.figma.com/v1/files/fileKey123").status_code == 200


def test_toolset_rows_hold_only_encrypted_grants(connections):
    service, dot, user = connections
    connect_figma(service, dot)
    result = toolset(service, dot, user)
    assert "private-fixture-token" not in json.dumps(
        [row for _, row in result.available], default=str
    )
    tool, row = result.resolve("figma__read_design")
    _, secret, _ = service.access(row)
    assert secret == "private-fixture-token"


def test_validate_rejects_extra_and_wrong_types():
    tool = write_tool()
    assert validate(tool, {"message": "Looks good"}) == {"message": "Looks good"}
    for bad in (
        {"message": "x", "extra": 1},
        {"message": 5},
        {},
        {"message": "x" * 501},
        "not an object",
    ):
        with pytest.raises(Denied):
            validate(tool, bad)
    enum = Tool(
        **{
            **write_tool().__dict__,
            "schema": {
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": ["a", "b"]},
                    "count": {"type": "integer", "maximum": 3},
                    "done": {"type": "boolean"},
                },
            },
        }
    )
    assert validate(enum, {"kind": "a", "count": 3, "done": False}) == {
        "kind": "a",
        "count": 3,
        "done": False,
    }
    for bad in ({"kind": "c"}, {"count": 4}, {"count": True}, {"count": 1.5}, {"done": "yes"}):
        with pytest.raises(Denied):
            validate(enum, bad)


def test_listing_reports_reconnect_for_missing_write_scopes(connections, isolated):
    service, dot, user = connections
    connect_figma(service, dot)
    service.dots.config.bud_tasks_enabled = True
    assert service.listing(dot, user)[0]["actions"] == "none"
    register(write_tool())
    assert service.listing(dot, user)[0]["actions"] == "reconnect"
    set_scopes(service, "file_content:write")
    assert service.listing(dot, user)[0]["actions"] == "ready"


def test_oauth_scopes_are_stored_on_the_connection(connections):
    service, dot, user = connections
    service.connect(
        "session",
        dot["workspace_id"],
        dot["id"],
        "figma",
        "fileKey123",
        "private-fixture-token",
        24,
        oauth={
            "kind": "oauth",
            "access": "private-fixture-token",
            "refresh": "",
            "token_expires": int(time.time()) + 3600,
            "scopes": ["file_content:read", "file_content:write"],
        },
    )
    assert service.rows(dot, user)[0]["scopes"] == "file_content:read file_content:write"
    connect_figma(service, dot)
    assert service.rows(dot, user)[0]["scopes"] == ""


def test_scopes_column_is_added_to_existing_databases(system):
    dots, dot, user = system
    with dots.store.tx() as db:
        db.execute(
            text(
                "CREATE TABLE bud_connections (id TEXT PRIMARY KEY, dot TEXT NOT NULL, "
                "workspace TEXT NOT NULL, user_id TEXT NOT NULL, provider TEXT NOT NULL, "
                "resource TEXT NOT NULL, dot_version INTEGER NOT NULL, secret TEXT NOT NULL, "
                "expires BIGINT NOT NULL, synced BIGINT NOT NULL DEFAULT 0, "
                "UNIQUE(dot,user_id,provider,resource))"
            )
        )
        db.execute(
            text(
                "INSERT INTO bud_connections(id,dot,workspace,user_id,provider,resource,"
                "dot_version,secret,expires) VALUES(:i,:d,:w,:u,'figma','fileKey123',1,'x',:e)"
            ),
            {
                "i": str(uuid4()),
                "d": dot["id"],
                "w": dot["workspace_id"],
                "u": user,
                "e": int(time.time()) + 3600,
            },
        )

    class Backend:  # the grant's maker is still a member and the Bud is unchanged
        def bud_task_authority(self, **_):
            return {"role": "member", "bud": {**dot, "version": 1}}

    for _ in range(2):
        BudConnections(dots, functions=Backend()).close()
    service = BudConnections(dots, functions=Backend())
    row = service.rows(dot, user)[0]
    service.close()
    assert row["scopes"] == "" and row["status"] == "Connected"


def add_search_grant(service, dot, user, kind):
    envelope = {"kind": kind, "workspace": dot["workspace_id"], "user": user}
    with service.store.tx() as db:
        db.execute(
            text(
                "INSERT INTO workspace_connections(id,workspace,provider,resource,"
                "connected_by,kind,secret,expires) VALUES(:id,:w,'search','pricing trends',"
                ":u,'token',:s,:e)"
            ),
            {
                "id": str(uuid4()),
                "w": dot["workspace_id"],
                "u": user,
                "s": service.store.cipher.encrypt(json.dumps(envelope).encode()).decode(),
                "e": int(time.time()) + 3600,
            },
        )


def test_app_web_search_is_blocked_in_background_tasks(connections):
    service, dot, user = connections
    add_search_grant(service, dot, user, "openai_search")
    background = toolset(service, dot, user)  # the worker has no session or run token
    assert "search__read_search" not in {f["name"] for f in background.functions()}
    [blocked] = [b for b in background.blocked if b["name"] == "search.read_search"]
    assert blocked["reason"] == "Web search is available in the app, not in background tasks yet."
    in_app = toolset(service, dot, user, session="session", run_token="run")
    assert "search__read_search" in {f["name"] for f in in_app.functions()}


def test_reads_take_their_mode_from_access_without_decrypting_again(connections, monkeypatch):
    service, dot, user = connections
    connect_figma(service, dot)
    result = toolset(service, dot, user)
    tool, row = result.resolve("figma__read_design", {})
    decrypted = []
    real = service.store.cipher.decrypt
    monkeypatch.setattr(
        service.store.cipher, "decrypt", lambda value: decrypted.append(1) or real(value)
    )
    grant, token, mode = service.access(row)
    with result.client() as client:
        output = tool.run(client, token, grant["resource"], {}, "key-1", mode=mode)
    assert output["records"]["name"] == "Product"
    assert len(decrypted) == 1  # access() only


def test_tool_blocked_when_role_does_not_fit(connections):
    service, dot, user = connections
    insert(service, dot, user, "github", "owner/web")
    finance = {**dot, "role": "Finance · Watch revenue and refunds"}
    result = toolset(service, finance, user)
    assert all(tool.provider != "github" for tool, _ in result.available)
    github = [b for b in result.blocked if b["provider"] == "github"]
    names = {t.name for t in tools() if t.provider == "github" and registry.offered(t, None)}
    assert {b["name"] for b in github} == names and names
    for blocked in github:
        assert blocked["reason"] == "not for this Bud"
        assert blocked["fix"] == "Use a Bud whose role works with GitHub"


def test_tool_shared_by_two_fitting_buds(connections, monkeypatch):
    service, dot, user = connections
    monkeypatch.setattr(service.dots.config, "notion_bud_writes", True)  # test-only
    insert(service, dot, user, "notion", str(uuid4()), scopes="aedrova:write")
    for role in ("Designer · Shape the brand", "Product · Plan the next release"):
        bud = {**dot, "id": str(uuid4()), "role": role}
        available = {tool.name for tool, _ in toolset(service, bud, user).available}
        assert {"notion.read_page", "notion.create_page"} <= available


def test_switched_off_tool_blocked(connections):
    service, dot, user = connections
    insert(service, dot, user, "notion", str(uuid4()))
    other = {**dot, "id": str(uuid4())}
    service.workspace.set_off(dot["workspace_id"], dot["id"], "notion", True)
    blocked = {b["name"]: b for b in toolset(service, dot, user).blocked}
    assert blocked["notion.read_page"]["reason"] == "switched off for this Bud"
    assert blocked["notion.read_page"]["fix"] == "Switch Notion back on for this Bud"
    assert "notion.read_page" in {t.name for t, _ in toolset(service, other, user).available}
    service.workspace.set_off(dot["workspace_id"], dot["id"], "notion", False)
    assert "notion.read_page" in {t.name for t, _ in toolset(service, dot, user).available}


def test_builder_gets_search_and_marketing_gets_figma(connections):
    service, dot, user = connections
    insert(service, dot, user, "search", "pricing trends")
    insert(service, dot, user, "figma", "fileKey123")
    builder = {**dot, "role": "Navigator · Ship the app"}
    marketing = {**dot, "id": str(uuid4()), "role": "Marketing · Grow the audience"}
    assert "search.read_search" in {
        t.name for t, _ in toolset(service, builder, user, session="s", run_token="r").available
    }
    assert "figma.read_design" in {t.name for t, _ in toolset(service, marketing, user).available}


def test_a_bud_that_switched_off_one_google_app_keeps_the_others(connections):
    service, dot, user = connections
    service.dots.config.google_docs_enabled = True
    insert(service, dot, user, "google", "me@example.com")
    builder = {**dot, "role": "Builder · Ship the product"}
    service.workspace.set_off(builder["workspace_id"], builder["id"], "google_sheets", True)
    result = toolset(service, builder, user)
    sheets = [b for b in result.blocked if b["provider"] == "google_sheets"]
    assert sheets and all(b["reason"] == "switched off for this Bud" for b in sheets)
    docs = [b for b in result.blocked if b["provider"] == "google_docs"]
    assert not any(b["reason"] in {"switched off for this Bud", "not for this Bud"} for b in docs)
