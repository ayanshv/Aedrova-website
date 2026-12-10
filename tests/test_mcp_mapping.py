"""Hosted MCP vendor tools: reviewed mappings, pinned schema hashes and drift (mock HTTP)."""

import json
import time

import httpx
import pytest
from test_bud_loop import WORKER, ScriptedModel, assess, finish
from test_bud_loop import env as loop_env  # noqa: F401
from test_dots import system as dot_system  # noqa: F401

from aedrova_site import bud_providers
from aedrova_site.bud_connections import BudConnections
from aedrova_site.bud_providers import Meta
from aedrova_site.bud_tasks.loop import run_task
from aedrova_site.bud_tools import registry
from aedrova_site.bud_tools.http import Uncertain
from aedrova_site.bud_tools.mcp import mapping
from aedrova_site.bud_tools.mcp.client import McpClient, McpError
from aedrova_site.bud_tools.mcp.mapping import McpTool, pin, register_vendor, schema_hash
from aedrova_site.bud_tools.registry import Toolset, function_name, toolset, validate
from aedrova_site.store import Denied

ENDPOINT = "https://mcp.acme.test/mcp"
TOKEN = "mcp-access-private"
ISSUES = {
    "type": "object",
    "properties": {"team": {"type": "string"}, "limit": {"type": "integer"}},
    "required": ["team"],
}
PROJECTS = {"type": "object", "properties": {"query": {"type": "string"}}}
CREATE = {
    "type": "object",
    "properties": {"title": {"type": "string"}, "workspace_hint": {"type": "string"}},
    "required": ["title"],
}


def live_tools():
    return [
        {"name": "list_issues", "description": "Vendor text", "inputSchema": ISSUES},
        {"name": "list_projects", "description": "Vendor text", "inputSchema": PROJECTS},
        {"name": "create_issue", "description": "Vendor text", "inputSchema": CREATE},
        {"name": "delete_everything", "description": "Unmapped", "inputSchema": {}},
    ]


MAPPED = [
    McpTool(
        vendor="list_issues",
        name="list_issues",
        title="Issues",
        description="List issues in an Acme team.",
        effect="read",
        risk="low",
        schema_hash=schema_hash(ISSUES),
    ),
    McpTool(
        vendor="list_projects",
        name="projects",
        title="Projects",
        description="List Acme projects.",
        effect="read",
        risk="low",
        schema_hash=schema_hash(PROJECTS),
    ),
    McpTool(
        vendor="create_issue",
        name="create_issue",
        title="Create issue",
        description="Create an Acme issue.",
        effect="write",
        risk="low",
        schema_hash=schema_hash(CREATE),
        drop_args=("workspace_hint",),
    ),
]


class Vendor:
    """A fake hosted MCP server."""

    def __init__(self):
        self.tools = live_tools()
        self.seen = []
        self.call_status = 200
        self.call_error = None
        self.call_result = {"content": [{"type": "text", "text": "ok"}], "isError": False}
        self.init_status = 200
        self.list_status = 200
        self.rpc_error = None  # JSON-RPC error text for tools/list and tools/call

    def __call__(self, request):
        assert request.url.host == "mcp.acme.test"
        assert request.headers["authorization"] == "Bearer " + TOKEN
        message = json.loads(request.content)
        self.seen.append(message)
        method = message.get("method")
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "initialize":
            if self.init_status != 200:
                return httpx.Response(self.init_status)
            return self.ok(message, {"protocolVersion": "2025-06-18", "capabilities": {}})
        if method in {"tools/list", "tools/call"} and self.rpc_error is not None:
            error = {"code": -32000, "message": self.rpc_error}
            return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "error": error})
        if method == "tools/list":
            if self.list_status != 200:
                return httpx.Response(self.list_status)
            return self.ok(message, {"tools": self.tools})
        if method == "tools/call":
            if self.call_error is not None:
                raise self.call_error
            if self.call_status != 200:
                return httpx.Response(self.call_status)
            return self.ok(message, self.call_result)
        return httpx.Response(404)

    @staticmethod
    def ok(message, result):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    def methods(self, name):
        return [m for m in self.seen if m.get("method") == name]


@pytest.fixture
def vendor():
    return Vendor()


@pytest.fixture
def system(dot_system, vendor, monkeypatch):  # noqa: F811
    dots, dot, user = dot_system
    monkeypatch.setitem(
        bud_providers.CATALOG, "acme", ("Acme", "Product", "Acme issues", "Account", {})
    )
    monkeypatch.setitem(bud_providers.META, "acme", Meta("mcp", {"product": True}))
    monkeypatch.setattr(registry, "_TOOLS", dict(registry._TOOLS))
    monkeypatch.setitem(registry.WRITE_FLAGS, "acme", "acme_bud_writes")
    monkeypatch.setattr(mapping, "_LIVE", {})
    monkeypatch.setattr(dots.config, "acme_mcp", True, raising=False)
    register_vendor("acme", ENDPOINT, MAPPED)
    connections = BudConnections(dots, transport=httpx.MockTransport(vendor))
    dots.connections = connections
    dot["role"] = "Product · Plan the next release"
    yield connections, dot, user
    connections.close()


def connect(connections, dot, user, *, access=TOKEN, resource="account"):
    envelope = {
        "kind": "mcp",
        "access": access,
        "refresh": "mcp-refresh-private",
        "token_expires": int(time.time()) + 3600,
        "issuer": "https://auth.acme.test",
    }
    connections.workspace.upsert(
        dot["workspace_id"],
        "acme",
        resource,
        user,
        "mcp",
        connections.store.cipher.encrypt(json.dumps(envelope).encode()).decode(),
        int(time.time()) + 86400,
        "",
    )
    return next(
        r
        for r in connections.workspace.rows(dot["workspace_id"])
        if r["provider"] == "acme" and r["resource"] == resource
    )


def acme(ts):
    available = {t.name: t for t, _ in ts.available if t.provider == "acme"}
    blocked = {b["name"]: b for b in ts.blocked if b["provider"] == "acme"}
    return available, blocked


def test_schema_hash_is_sorted_compact_sha256_prefix():
    a = {"b": 1, "a": {"y": 2, "x": 1}}
    b = {"a": {"x": 1, "y": 2}, "b": 1}
    assert schema_hash(a) == schema_hash(b)
    assert len(schema_hash(a)) == 16
    assert schema_hash(a) != schema_hash({"b": 2, "a": {"y": 2, "x": 1}})


def test_unmapped_vendor_tool_is_never_offered_or_listed(system):
    connections, dot, user = system
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)
    available, blocked = acme(ts)
    assert set(available) == {"acme.list_issues", "acme.projects"}
    everything = json.dumps([ts.functions(), ts.blocked, [t.name for t in registry.tools()]])
    assert "delete_everything" not in everything


def test_model_schema_is_the_live_schema_after_the_hash_check(system):
    connections, dot, user = system
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)
    [issues] = [f for f in ts.functions() if f["name"] == "acme__list_issues"]
    assert issues["parameters"] == ISSUES
    assert issues["description"] == "List issues in an Acme team."
    tool, _ = ts.resolve("acme__list_issues", {"team": "ENG"})
    assert validate(tool, {"team": "ENG"}) == {"team": "ENG"}
    with pytest.raises(Denied):
        validate(tool, {"team": "ENG", "extra": 1})


def test_hash_mismatch_blocks_only_that_tool(system, vendor):
    connections, dot, user = system
    connect(connections, dot, user)
    changed = {**ISSUES, "properties": {**ISSUES["properties"], "assignee": {"type": "string"}}}
    vendor.tools[0] = {**vendor.tools[0], "inputSchema": changed}
    ts = toolset(connections, dot, user)
    available, blocked = acme(ts)
    assert set(available) == {"acme.projects"}
    entry = blocked["acme.list_issues"]
    assert entry["reason"] == "changed by Acme, under review"
    assert entry["fix"] == "Aedrova will update this tool"
    assert entry["drift"] == {
        "tool": "acme.list_issues",
        "expected": schema_hash(ISSUES),
        "actual": schema_hash(changed),
    }
    assert "acme__list_issues" not in json.dumps(ts.functions())
    assert "assignee" not in json.dumps(ts.functions())


def test_removed_tool_blocks(system, vendor):
    connections, dot, user = system
    connect(connections, dot, user)
    vendor.tools = [t for t in vendor.tools if t["name"] != "list_projects"]
    available, blocked = acme(toolset(connections, dot, user))
    assert "acme.projects" not in available and "acme.list_issues" in available
    assert blocked["acme.projects"]["reason"] == "changed by Acme, under review"
    assert blocked["acme.projects"]["drift"]["actual"] is None


def test_write_tool_hidden_while_flag_off(system, monkeypatch):
    connections, dot, user = system
    connect(connections, dot, user)
    available, blocked = acme(toolset(connections, dot, user))
    assert "acme.create_issue" not in available and "acme.create_issue" not in blocked
    monkeypatch.setattr(connections.dots.config, "acme_bud_writes", True, raising=False)
    available, _ = acme(toolset(connections, dot, user))
    schema = available["acme.create_issue"].schema
    assert "workspace_hint" not in schema["properties"] and schema["required"] == ["title"]


def test_write_tool_needs_a_write_flag(monkeypatch):
    monkeypatch.setitem(
        bud_providers.CATALOG, "acme", ("Acme", "Product", "Acme issues", "Account", {})
    )
    monkeypatch.setattr(registry, "_TOOLS", dict(registry._TOOLS))
    monkeypatch.delitem(registry.WRITE_FLAGS, "acme", raising=False)
    with pytest.raises(ValueError):
        register_vendor("acme", ENDPOINT, [MAPPED[2]])


def run_tool(connections, ts, function, arguments):
    tool, row = ts.resolve(function, arguments)
    grant, token, _ = connections.access(row)
    with ts.client() as client:
        result = tool.run(client, token, grant["resource"], validate(tool, arguments), "k1")
        return tool, client, token, result


def test_result_is_capped_and_untrusted(system, vendor):
    connections, dot, user = system
    connect(connections, dot, user)
    vendor.call_result = {"content": [{"type": "text", "text": "x" * 50_000}], "isError": False}
    ts = toolset(connections, dot, user)
    tool, client, token, result = run_tool(connections, ts, "acme__list_issues", {"team": "ENG"})
    assert result["untrusted"] is True
    assert len(result["content"]) <= 12_000
    assert len(json.dumps(result)) <= 12_200
    assert TOKEN not in json.dumps(result)
    assert tool.verify is None  # reads are not verified; their result is untrusted text
    [call] = vendor.methods("tools/call")
    assert call["params"] == {"name": "list_issues", "arguments": {"team": "ENG"}}


def test_read_error_result_is_untrusted_text_not_unconfirmed(system, vendor):
    connections, dot, user = system
    connect(connections, dot, user)
    vendor.call_result = {"content": [{"type": "text", "text": "No such team"}], "isError": True}
    ts = toolset(connections, dot, user)
    tool, client, token, result = run_tool(connections, ts, "acme__list_issues", {"team": "X"})
    assert tool.verify is None
    assert result == {"content": "No such team", "is_error": True, "untrusted": True}


def test_write_error_result_is_not_verified(system, vendor, monkeypatch):
    connections, dot, user = system
    monkeypatch.setattr(connections.dots.config, "acme_bud_writes", True, raising=False)
    connect(connections, dot, user)
    vendor.call_result = {"content": [{"type": "text", "text": "Refused"}], "isError": True}
    ts = toolset(connections, dot, user)
    tool, client, token, result = run_tool(connections, ts, "acme__create_issue", {"title": "A"})
    assert tool.verify(client, token, "account", result) is False


@pytest.mark.parametrize("vendor_text", ["Reconnect now", "Needs authorization"])
def test_vendor_error_text_is_detail_after_a_fixed_message(system, vendor, vendor_text):
    from aedrova_site.bud_tools.http import VendorError

    connections, dot, user = system
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)
    vendor.rpc_error = vendor_text
    with pytest.raises(VendorError) as caught:
        run_tool(connections, ts, "acme__list_issues", {"team": "ENG"})
    assert str(caught.value) == "Acme returned an error."
    assert caught.value.detail == vendor_text


def test_vendor_error_text_while_listing_never_asks_for_authorization(system, vendor):
    connections, dot, user = system
    connect(connections, dot, user)
    vendor.rpc_error = "Needs authorization"
    _, blocked = acme(toolset(connections, dot, user))
    assert blocked["acme.list_issues"]["reason"] == "temporarily unavailable"
    [row] = connections.workspace.rows(dot["workspace_id"])
    assert row["status"] == "Connected"


def test_a_401_while_listing_marks_the_connection_needs_authorization(system, vendor):
    connections, dot, user = system
    connect(connections, dot, user)
    elsewhere = {**dot, "workspace_id": str(__import__("uuid").uuid4())}
    connect(connections, elsewhere, user)
    vendor.list_status = 401
    _, blocked = acme(toolset(connections, dot, user))
    assert blocked["acme.list_issues"]["reason"] == "needs authorization"
    [row] = connections.workspace.rows(dot["workspace_id"])
    assert row["status"] == "Needs authorization"
    [other] = connections.workspace.rows(elsewhere["workspace_id"])
    assert other["status"] == "Connected"


def test_each_call_uses_a_fresh_session_and_drops_dropped_args(system, vendor, monkeypatch):
    connections, dot, user = system
    monkeypatch.setattr(connections.dots.config, "acme_bud_writes", True, raising=False)
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)
    tool, row = ts.resolve("acme__create_issue", {"title": "A"})
    with ts.client() as client:
        tool.run(client, TOKEN, "account", {"title": "A", "workspace_hint": "w"}, "k1")
        tool.run(client, TOKEN, "account", {"title": "B"}, "k2")
    calls = vendor.methods("tools/call")
    assert [c["params"]["arguments"] for c in calls] == [{"title": "A"}, {"title": "B"}]
    # One initialize for the tool list, then one per call: sessions are never reused.
    assert len(vendor.methods("initialize")) == 3


@pytest.mark.parametrize(
    ("status", "error"),
    [(500, None), (503, None), (200, httpx.ReadTimeout("slow")), (200, httpx.ReadError("cut"))],
)
def test_write_failing_after_send_is_uncertain(system, vendor, monkeypatch, status, error):
    connections, dot, user = system
    monkeypatch.setattr(connections.dots.config, "acme_bud_writes", True, raising=False)
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)
    vendor.call_status, vendor.call_error = status, error
    with pytest.raises(Uncertain):
        run_tool(connections, ts, "acme__create_issue", {"title": "A"})


def test_write_deadline_after_send_is_uncertain(system, vendor, monkeypatch):
    connections, dot, user = system
    monkeypatch.setattr(connections.dots.config, "acme_bud_writes", True, raising=False)
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)

    def clock():  # the call's 30 second deadline passes once the vendor has the request
        return 100 if vendor.methods("tools/call") else 0

    monkeypatch.setattr(mapping, "McpClient", lambda *a, **k: McpClient(*a, **k, clock=clock))
    with pytest.raises(Uncertain):
        run_tool(connections, ts, "acme__create_issue", {"title": "A"})


@pytest.mark.parametrize(
    ("status", "error"),
    [(401, None), (429, None), (400, None), (200, httpx.ConnectError("refused"))],
)
def test_write_refused_before_running_stays_plain(system, vendor, monkeypatch, status, error):
    connections, dot, user = system
    monkeypatch.setattr(connections.dots.config, "acme_bud_writes", True, raising=False)
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)
    vendor.call_status, vendor.call_error = status, error
    with pytest.raises(McpError) as caught:
        run_tool(connections, ts, "acme__create_issue", {"title": "A"})
    assert not isinstance(caught.value, Uncertain)
    if status == 401:
        assert str(caught.value) == "Needs authorization"


def test_write_whose_handshake_fails_stays_plain(system, vendor, monkeypatch):
    connections, dot, user = system
    monkeypatch.setattr(connections.dots.config, "acme_bud_writes", True, raising=False)
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)
    vendor.init_status = 503
    with pytest.raises(McpError) as caught:
        run_tool(connections, ts, "acme__create_issue", {"title": "A"})
    assert not isinstance(caught.value, Uncertain)
    assert not vendor.methods("tools/call")


@pytest.mark.parametrize(("status", "error"), [(500, None), (200, httpx.ReadTimeout("slow"))])
def test_read_failure_stays_plain(system, vendor, status, error):
    connections, dot, user = system
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)
    vendor.call_status, vendor.call_error = status, error
    with pytest.raises(McpError) as caught:
        run_tool(connections, ts, "acme__list_issues", {"team": "ENG"})
    assert not isinstance(caught.value, Uncertain)


def test_tool_list_is_cached_per_connection_for_ten_minutes(system, vendor, monkeypatch):
    connections, dot, user = system
    now = [1000.0]
    monkeypatch.setattr(mapping, "clock", lambda: now[0])
    connect(connections, dot, user)
    toolset(connections, dot, user)
    toolset(connections, dot, user)
    assert len(vendor.methods("tools/list")) == 1
    now[0] += 599
    toolset(connections, dot, user)
    assert len(vendor.methods("tools/list")) == 1
    now[0] += 2
    toolset(connections, dot, user)
    assert len(vendor.methods("tools/list")) == 2


def test_reconnect_drops_the_cached_tool_list(system, vendor):
    connections, dot, user = system
    connect(connections, dot, user)
    toolset(connections, dot, user)
    vendor.tools[0] = {**vendor.tools[0], "inputSchema": {"type": "object"}}
    connect(connections, dot, user)  # a member reconnects: a new secret
    _, blocked = acme(toolset(connections, dot, user))
    assert len(vendor.methods("tools/list")) == 2
    assert blocked["acme.list_issues"]["reason"] == "changed by Acme, under review"


def test_cache_is_never_shared_across_workspaces(system, vendor):
    connections, dot, user = system
    row = connect(connections, dot, user)

    class Other:
        transport = connections.transport

        def access(self, grant, *, force=False):
            return grant, TOKEN, True

    memo = {}
    live = registry._TOOLS["acme.list_issues"].live
    live(Other(), row, Toolset(Other()).client, memo)
    assert len(vendor.methods("tools/list")) == 1
    live(Other(), {**row, "workspace": "another-workspace"}, Toolset(Other()).client, {})
    assert len(vendor.methods("tools/list")) == 2


def test_unreachable_vendor_blocks_its_tools_and_is_asked_once(system, vendor):
    connections, dot, user = system
    connect(connections, dot, user)
    vendor.tools = "not a list"
    available, blocked = acme(toolset(connections, dot, user))
    assert not available
    assert {b["reason"] for b in blocked.values()} == {"temporarily unavailable"}
    assert len(vendor.methods("tools/list")) == 1


def test_pin_returns_every_live_hash(vendor):
    client = httpx.Client(transport=httpx.MockTransport(vendor))
    pinned = pin("github", McpClient(ENDPOINT, TOKEN, client))
    assert pinned["list_issues"] == schema_hash(ISSUES)
    assert set(pinned) == {t["name"] for t in live_tools()}


def test_validate_accepts_nullable_types_and_refuses_unknown_ones():
    tool = registry.Tool(
        name="figma.x",
        provider="figma",
        title="X",
        description="X",
        schema={"type": "object", "properties": {"a": {"type": ["string", "null"]}}},
        effect="read",
        risk="low",
        scopes=frozenset(),
        run=None,
        verify=None,
        find=None,
    )
    assert validate(tool, {"a": None}) == {"a": None}
    assert validate(tool, {"a": "s"}) == {"a": "s"}
    with pytest.raises(Denied):
        validate(tool, {"a": 1})
    odd = registry.Tool(**{**tool.__dict__, "schema": {"properties": {"a": {"type": "x"}}}})
    with pytest.raises(Denied):
        validate(odd, {"a": 1})


def test_drift_is_recorded_once_per_task_per_tool(loop_env):  # noqa: F811
    drift = {"tool": "acme.list_issues", "expected": "a" * 16, "actual": None}
    for name in ("acme.list_issues", "acme.projects"):
        loop_env.toolset.blocked.append(
            {
                "name": name,
                "provider": "acme",
                "reason": "changed by Acme, under review",
                "fix": "Aedrova will update this tool",
                "drift": {**drift, "tool": name},
            }
        )
    task = loop_env.task()
    model = ScriptedModel(assess(), finish("Nothing to do."))
    run_task(task, loop_env.deps(model), WORKER)
    rows = [
        r
        for r in loop_env.activity.recent(loop_env.workspace, loop_env.user)
        if r["kind"] == "tool_drift"
    ]
    assert sorted(r["details"]["tool"] for r in rows) == ["acme.list_issues", "acme.projects"]
    assert all(r["task"] == task["id"] for r in rows)
    # A resumed run of the same task never records it again.
    from aedrova_site.bud_tasks import loop as loop_module

    runner = loop_module._Run(task, loop_env.deps(ScriptedModel()), WORKER)
    runner.toolset = loop_env.toolset
    runner._record_drift()
    again = [
        r
        for r in loop_env.activity.recent(loop_env.workspace, loop_env.user)
        if r["kind"] == "tool_drift"
    ]
    assert len(again) == 2


def test_function_name_of_mapped_tool():
    assert function_name("acme.list_issues") == "acme__list_issues"


def connect_figma(connections, dot, user):
    connections.workspace.upsert(
        dot["workspace_id"],
        "figma",
        "fileKey123",
        user,
        "token",
        connections.store.cipher.encrypt(b"figma-private-token").decode(),
        int(time.time()) + 86400,
        "",
    )


@pytest.mark.parametrize("where", ["access", "endpoint"])
def test_unexpected_vendor_failure_blocks_only_that_vendor(
    system, vendor, monkeypatch, caplog, where
):
    connections, dot, user = system
    connect(connections, dot, user)
    connect_figma(connections, dot, user)
    if where == "access":
        original = connections.access

        def access(grant, *, force=False):
            if grant["provider"] == "acme":
                raise RuntimeError("private detail")
            return original(grant, force=force)

        monkeypatch.setattr(connections, "access", access)
    else:

        def endpoint(row, config):
            raise RuntimeError("private detail")

        register_vendor("acme", endpoint, MAPPED)
    ts = toolset(connections, dot, user)
    available, blocked = acme(ts)
    assert not available
    assert {b["reason"] for b in blocked.values()} == {"temporarily unavailable"}
    assert any(t.provider == "figma" for t, _ in ts.available)
    assert "private detail" not in caplog.text
    assert "RuntimeError" in caplog.text


def test_failing_vendor_is_asked_again_only_after_a_minute(system, vendor, monkeypatch):
    connections, dot, user = system
    now = [1000.0]
    monkeypatch.setattr(mapping, "clock", lambda: now[0])
    connect(connections, dot, user)
    vendor.tools = "not a list"
    toolset(connections, dot, user)
    now[0] += 59
    _, blocked = acme(toolset(connections, dot, user))
    assert blocked["acme.list_issues"]["reason"] == "temporarily unavailable"
    assert len(vendor.methods("tools/list")) == 1
    now[0] += 2
    vendor.tools = live_tools()
    available, _ = acme(toolset(connections, dot, user))
    assert len(vendor.methods("tools/list")) == 2
    assert "acme.list_issues" in available


def test_reconnect_skips_the_failure_wait(system, vendor):
    connections, dot, user = system
    connect(connections, dot, user)
    vendor.tools = "not a list"
    toolset(connections, dot, user)
    vendor.tools = live_tools()
    connect(connections, dot, user)  # a new secret
    available, _ = acme(toolset(connections, dot, user))
    assert len(vendor.methods("tools/list")) == 2
    assert "acme.list_issues" in available


def test_resource_choice_is_never_sent_to_the_vendor(system, vendor):
    connections, dot, user = system
    connect(connections, dot, user)
    connect(connections, dot, user, resource="second")
    ts = toolset(connections, dot, user)
    [issues] = [f for f in ts.functions() if f["name"] == "acme__list_issues"]
    assert issues["parameters"]["properties"]["resource"]["enum"] == ["account", "second"]
    _, _, _, _ = run_tool(
        connections, ts, "acme__list_issues", {"team": "ENG", "resource": "second"}
    )
    [call] = vendor.methods("tools/call")
    assert call["params"]["arguments"] == {"team": "ENG"}


DOCS = {
    "type": "object",
    "properties": {"resource": {"type": "string"}},
    "required": ["resource"],
}
FIND_DOC = McpTool(
    vendor="find_doc",
    name="find_doc",
    title="Doc",
    description="Find a doc.",
    effect="read",
    risk="low",
    schema_hash=schema_hash(DOCS),
)


def test_vendor_resource_argument_conflicts_with_two_connections(system, vendor):
    connections, dot, user = system
    register_vendor("acme", ENDPOINT, [*MAPPED, FIND_DOC])
    vendor.tools.append({"name": "find_doc", "inputSchema": DOCS})
    connect(connections, dot, user)
    connect(connections, dot, user, resource="second")
    available, blocked = acme(toolset(connections, dot, user))
    assert "acme.find_doc" not in available and "acme.list_issues" in available
    assert blocked["acme.find_doc"]["reason"] == "conflicts with Aedrova's resource choice"


def test_vendor_resource_argument_is_kept_with_one_connection(system, vendor):
    connections, dot, user = system
    register_vendor("acme", ENDPOINT, [*MAPPED, FIND_DOC])
    vendor.tools.append({"name": "find_doc", "inputSchema": DOCS})
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)
    run_tool(connections, ts, "acme__find_doc", {"resource": "doc-1"})
    [call] = vendor.methods("tools/call")
    assert call["params"]["arguments"] == {"resource": "doc-1"}


def test_readiness_toolset_never_asks_the_vendor_and_never_runs_its_tools(system, vendor):
    connections, dot, user = system
    connect(connections, dot, user)
    ts = toolset(connections, dot, user, live=False)
    assert not vendor.seen
    assert "acme.list_issues" in {t.name for t, _ in ts.available}
    with pytest.raises(Denied, match="cannot use"):
        ts.resolve("acme__list_issues", {"team": "ENG"})
