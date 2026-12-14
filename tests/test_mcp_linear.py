"""Linear over its hosted MCP server, replaying the pinned tool list (mock HTTP)."""

import json
import time
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_dots import system as dot_system  # noqa: F401

from aedrova_site.bud_connections import BudConnections
from aedrova_site.bud_oauth import BudOAuth
from aedrova_site.bud_providers import CATALOG, META, validate_resource
from aedrova_site.bud_tools import registry
from aedrova_site.bud_tools.mcp import auth, linear, mapping
from aedrova_site.bud_tools.mcp.client import McpClient
from aedrova_site.bud_tools.mcp.mapping import pin
from aedrova_site.bud_tools.registry import WRITE_FLAGS, function_name, toolset, validate
from aedrova_site.config import Config
from aedrova_site.store import Denied

FIXTURE = json.loads((Path(__file__).parent / "fixtures/mcp/linear_tools.json").read_text())
ENDPOINT = "https://mcp.linear.app/mcp"
ISSUER = "https://mcp.linear.app"
TOKEN = "linear-access-private"
READS = {
    "linear.list_teams",
    "linear.list_projects",
    "linear.list_issues",
    "linear.get_issue",
    "linear.list_comments",
    "linear.list_issue_statuses",
}
WRITES = {"linear.create_issue", "linear.update_issue", "linear.create_comment"}
PRM = {
    "resource": ENDPOINT,
    "authorization_servers": [ISSUER],
    "scopes_supported": ["read", "write"],
    "bearer_methods_supported": ["header"],
}
ASM = {
    "issuer": ISSUER,
    "authorization_endpoint": ISSUER + "/authorize",
    "token_endpoint": ISSUER + "/token",
    "registration_endpoint": ISSUER + "/register",
    "response_types_supported": ["code"],
    "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post", "none"],
    "code_challenge_methods_supported": ["S256"],
}


class Linear:
    """A fake mcp.linear.app: OAuth metadata, registration, token and the MCP endpoint."""

    def __init__(self):
        self.tools = json.loads(json.dumps(FIXTURE["tools"]))
        self.prm = dict(PRM)
        self.seen = []
        self.list_status = 200
        self.call_result = {"content": [{"type": "text", "text": "ok"}], "isError": False}

    def __call__(self, request):
        assert request.url.host in {"mcp.linear.app", "evil.example"}
        path = request.url.path
        if path == "/.well-known/oauth-protected-resource/mcp":
            return httpx.Response(200, json=self.prm)
        if path == "/.well-known/oauth-authorization-server":
            self.seen.append({"metadata": str(request.url)})
            asm = dict(ASM, issuer="https://" + request.url.host)
            return httpx.Response(200, json=asm)
        if path == "/register":
            return httpx.Response(201, json={"client_id": "aedrova", "client_secret": "s" * 32})
        if path == "/token":
            return httpx.Response(
                200,
                json={
                    "access_token": TOKEN,
                    "refresh_token": "linear-refresh-private",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                },
            )
        assert path == "/mcp"
        assert request.headers["authorization"] == "Bearer " + TOKEN
        message = json.loads(request.content)
        self.seen.append(message)
        method = message.get("method")
        if method == "notifications/initialized":
            return httpx.Response(202)
        if method == "initialize":
            return self.ok(message, {"protocolVersion": "2025-06-18", "capabilities": {}})
        if method == "tools/list":
            if self.list_status != 200:
                return httpx.Response(self.list_status)
            return self.ok(message, {"tools": self.tools})
        if method == "tools/call":
            return self.ok(message, self.call_result)
        return httpx.Response(404)

    @staticmethod
    def ok(message, result):
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})

    def methods(self, name):
        return [m for m in self.seen if m.get("method") == name]


@pytest.fixture
def vendor():
    return Linear()


@pytest.fixture
def system(dot_system, vendor, monkeypatch):  # noqa: F811
    dots, dot, user = dot_system
    monkeypatch.setattr(mapping, "_LIVE", {})
    transport = httpx.MockTransport(vendor)
    connections = BudConnections(dots, transport=transport)
    connections.oauth = BudOAuth(connections, transport=transport)
    dots.connections = connections
    monkeypatch.setattr(dots.config, "linear_mcp", True)
    dot["role"] = "Product · Plan the next release"
    yield connections, dot, user
    connections.close()


def connect(connections, dot, user):
    envelope = {
        "kind": "mcp",
        "access": TOKEN,
        "refresh": "linear-refresh-private",
        "token_expires": int(time.time()) + 3600,
        "issuer": ISSUER,
    }
    connections.workspace.upsert(
        dot["workspace_id"],
        "linear",
        "workspace",
        user,
        "mcp",
        connections.store.cipher.encrypt(json.dumps(envelope).encode()).decode(),
        int(time.time()) + 86400,
        "",
    )


def linear_tools(ts):
    available = {t.name: t for t, _ in ts.available if t.provider == "linear"}
    blocked = {b["name"]: b for b in ts.blocked if b["provider"] == "linear"}
    return available, blocked


def writes_on(connections, monkeypatch):
    monkeypatch.setattr(connections.dots.config, "linear_bud_writes", True)


def test_linear_is_an_mcp_provider_for_product_and_builder_buds():
    assert CATALOG["linear"][0] == "Linear"
    assert CATALOG["linear"][4] == {}  # no native reads: every tool comes over MCP
    assert META["linear"].kind == "mcp"
    assert META["linear"].roles == {"product": True, "builder": True}
    assert auth.MCP_ENDPOINTS["linear"] == ENDPOINT
    assert auth.MCP_ISSUERS["linear"] == ISSUER


def test_writes_flag_defaults_off():
    assert WRITE_FLAGS["linear"] == "linear_bud_writes"
    assert Config().linear_bud_writes is False


def test_fixture_replays_to_the_pinned_hashes(vendor):
    with httpx.Client(transport=httpx.MockTransport(vendor)) as client:
        pinned = pin("linear", McpClient(ENDPOINT, TOKEN, client))
    for spec in linear.TOOLS:
        assert pinned[spec.vendor] == spec.schema_hash, spec.name
    assert {"linear." + spec.name for spec in linear.TOOLS} == READS | WRITES


def test_reads_are_low_risk_and_only_update_issue_is_consequential():
    specs = {"linear." + spec.name: spec for spec in linear.TOOLS}
    assert {name for name, s in specs.items() if s.effect == "read"} == READS
    assert {name for name, s in specs.items() if s.effect == "write"} == WRITES
    assert specs["linear.update_issue"].risk == "consequential"
    assert all(s.risk == "low" for n, s in specs.items() if n != "linear.update_issue")
    assert {s.vendor for s in specs.values()} == {
        "list_teams",
        "list_projects",
        "list_issues",
        "get_issue",
        "list_comments",
        "list_issue_statuses",
        "save_issue",
        "save_comment",
    }


def test_every_mapped_name_resolves(system, monkeypatch):
    connections, dot, user = system
    writes_on(connections, monkeypatch)
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)
    available, blocked = linear_tools(ts)
    assert set(available) == READS | WRITES, blocked
    for name in READS | WRITES:
        tool, row = ts.resolve(function_name(name))
        assert tool.name == name and row["provider"] == "linear"


def test_update_issue_blocked_while_writes_flag_off(system):
    connections, dot, user = system
    connect(connections, dot, user)
    available, _ = linear_tools(toolset(connections, dot, user))
    assert set(available) == READS
    functions = json.dumps(toolset(connections, dot, user).functions())
    assert "linear__update_issue" not in functions


def test_product_and_builder_buds_see_list_issues_and_finance_does_not(system):
    connections, dot, user = system
    connect(connections, dot, user)
    for role in ("Product · Plan", "Builder · Ship"):
        dot["role"] = role
        available, _ = linear_tools(toolset(connections, dot, user))
        assert "linear.list_issues" in available, role
    dot["role"] = "Finance · Watch revenue"
    available, blocked = linear_tools(toolset(connections, dot, user))
    assert not available
    assert blocked["linear.list_issues"]["reason"] == "not for this Bud"


def test_deleting_or_unmapped_vendor_tools_are_never_offered(system, monkeypatch):
    connections, dot, user = system
    writes_on(connections, monkeypatch)
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)
    everything = json.dumps(
        [ts.functions(), ts.blocked, [t.name for t in registry.tools()]], default=str
    )
    for vendor_only in ("delete_comment", "delete_attachment", "save_project", "list_users"):
        assert vendor_only not in everything


def test_write_schemas_split_create_from_update(system, monkeypatch):
    connections, dot, user = system
    writes_on(connections, monkeypatch)
    connect(connections, dot, user)
    available, _ = linear_tools(toolset(connections, dot, user))
    create = available["linear.create_issue"].schema
    update = available["linear.update_issue"].schema
    comment = available["linear.create_comment"].schema
    assert "id" not in create["properties"] and "template" in create["properties"]
    assert "id" in update["required"]
    assert "id" not in comment["properties"] and comment["required"] == ["body"]
    with pytest.raises(Denied):
        validate(available["linear.update_issue"], {"title": "No id"})


def test_writes_call_the_vendor_tool(system, vendor, monkeypatch):
    connections, dot, user = system
    writes_on(connections, monkeypatch)
    connect(connections, dot, user)
    ts = toolset(connections, dot, user)
    for function, arguments in (
        ("linear__create_issue", {"title": "Ship it", "team": "ENG"}),
        ("linear__update_issue", {"id": "ENG-1", "priority": 2}),
        ("linear__create_comment", {"issueId": "ENG-1", "body": "Done"}),
    ):
        tool, row = ts.resolve(function, arguments)
        grant, token, _ = connections.access(row)
        with ts.client() as client:
            result = tool.run(client, token, grant["resource"], validate(tool, arguments), "k")
        assert result["untrusted"] is True
    calls = [(c["params"]["name"], c["params"]["arguments"]) for c in vendor.methods("tools/call")]
    assert calls == [
        ("save_issue", {"title": "Ship it", "team": "ENG"}),
        ("save_issue", {"id": "ENG-1", "priority": 2}),
        ("save_comment", {"issueId": "ENG-1", "body": "Done"}),
    ]


def test_a_changed_linear_tool_is_held_for_review(system, vendor):
    connections, dot, user = system
    connect(connections, dot, user)
    vendor.tools[2]["inputSchema"]["properties"]["secretField"] = {"type": "string"}
    available, blocked = linear_tools(toolset(connections, dot, user))
    assert "linear.list_issues" not in available
    assert blocked["linear.list_issues"]["reason"] == "changed by Linear, under review"


def test_discovery_refuses_an_issuer_other_than_linears(vendor):
    vendor.prm["authorization_servers"] = ["https://evil.example"]
    with httpx.Client(transport=httpx.MockTransport(vendor)) as client:
        with pytest.raises(Denied):
            auth.discover(ENDPOINT, client, issuer=auth.MCP_ISSUERS["linear"])
    assert not [s for s in vendor.seen if "evil.example" in str(s)]


def test_resource_is_the_linear_workspace():
    assert validate_resource("linear", "workspace") == "workspace"
    for other in ("", "acme", "https://linear.app/acme", "owner/repo"):
        with pytest.raises(Denied):
            validate_resource("linear", other)


def signed_in(connections, dot, user):
    oauth = connections.oauth
    started = oauth.start("session", dot["workspace_id"], None, "linear", "", 24)
    _, payload = oauth.authorize(started["state"], user)
    return oauth, started["state"], payload


def test_sign_in_connects_the_workspace_after_listing_tools(system, vendor):
    connections, dot, user = system
    oauth, state, payload = signed_in(connections, dot, user)
    result = oauth.callback("linear", state, payload["proof"], "the-code")
    assert result["connected"] is True
    [row] = connections.workspace.rows(dot["workspace_id"])
    assert row["provider"] == "linear" and row["resource"] == "workspace"
    assert row["kind"] == "mcp" and row["status"] == "Connected"
    assert len(vendor.methods("tools/list")) == 1
    assert oauth.status("session", state)["status"] == "connected"


@pytest.mark.parametrize("status", [401, 500])
def test_sign_in_fails_clearly_when_tools_cannot_be_listed(system, vendor, status):
    connections, dot, user = system
    vendor.list_status = status
    oauth, state, payload = signed_in(connections, dot, user)
    with pytest.raises(Denied, match=r"^Linear did not let Aedrova list its tools\."):
        oauth.callback("linear", state, payload["proof"], "the-code")
    assert connections.workspace.rows(dot["workspace_id"]) == []
    assert oauth.status("session", state)["status"] == "failed"


def test_a_pasted_token_is_refused(system):
    connections, dot, _ = system
    with pytest.raises(Denied, match="account sign-in"):
        connections.connect_workspace(
            "session", dot["workspace_id"], "linear", "workspace", "lin_api_" + "x" * 32, 24
        )
    with connections.store.tx() as db:
        assert db.execute(text("SELECT COUNT(*) FROM workspace_connections")).scalar() == 0


def test_catalog_reports_linear_sign_in_supported_and_available(tmp_path):
    from aedrova_site.app import create_app

    app = create_app(
        Config(
            database=f"sqlite:///{tmp_path / 'catalog.db'}",
            encryption_key=Fernet.generate_key().decode(),
            dots_enabled=True,
            linear_mcp=True,
        )
    )
    app.state.identity.user = MagicMock(return_value={"id": "owner"})
    with TestClient(app) as client:
        response = client.get("/api/buds/connectors", headers={"authorization": "Bearer fixture"})
    entry = {p["id"]: p for p in response.json()["providers"]}["linear"]
    assert entry["kind"] == "mcp"
    assert entry["oauth_supported"] is True
    assert entry["oauth_available"] is True
    assert entry["roles"] == {"product": True, "builder": True}


def test_linear_stays_off_until_its_flag_is_on(system, monkeypatch):
    connections, dot, user = system
    assert Config().linear_mcp is False
    monkeypatch.setattr(connections.dots.config, "linear_mcp", False)
    hint = "Linear is being set up. It will be available soon."
    assert connections.oauth.setup_hint("linear") == hint
    assert not connections.oauth.available("linear")
    with pytest.raises(Denied, match="^Linear is being set up"):
        connections.oauth.start("session", dot["workspace_id"], None, "linear", "", 24)
    connect(connections, dot, user)
    available, blocked = linear_tools(toolset(connections, dot, user))
    assert not available and blocked
    assert {(b["reason"], b["fix"]) for b in blocked.values()} == {
        ("being set up", "Linear will be available soon")
    }
