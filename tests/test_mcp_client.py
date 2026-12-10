import json

import httpx
import pytest

from aedrova_site.bud_tools.mcp.client import McpClient, McpError
from aedrova_site.store import Denied

ENDPOINT = "https://mcp.example.test/mcp"


class Server:
    """A scripted MCP server: ``reply(message, request)`` returns an httpx.Response."""

    def __init__(self, reply):
        self.reply = reply
        self.requests = []

    def __call__(self, request):
        message = json.loads(request.content)
        self.requests.append((message, request))
        if message.get("method") == "notifications/initialized":
            return httpx.Response(202)
        if message.get("method") == "initialize":
            return httpx.Response(
                200,
                json={
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "result": {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "test", "version": "1"},
                    },
                },
                headers={"Mcp-Session-Id": "session-abc"},
            )
        return self.reply(message, request)

    def methods(self):
        return [message.get("method") for message, _ in self.requests]


def make(reply):
    server = Server(reply)
    client = httpx.Client(transport=httpx.MockTransport(server), follow_redirects=False)
    return McpClient(ENDPOINT, "secret-token", client), server


def ok(message, result):
    return httpx.Response(200, json={"jsonrpc": "2.0", "id": message["id"], "result": result})


def test_mcp_error_is_denied():
    assert issubclass(McpError, Denied)


def test_json_response_and_initialize_handshake():
    def reply(message, request):
        assert message["method"] == "tools/call"
        assert message["params"] == {"name": "get_issue", "arguments": {"id": "A-1"}}
        return ok(
            message,
            {
                "content": [{"type": "text", "text": "hello"}],
                "structuredContent": {"id": "A-1"},
                "isError": False,
            },
        )

    mcp, server = make(reply)
    result = mcp.call("get_issue", {"id": "A-1"})
    assert result == {
        "content": [{"type": "text", "text": "hello"}],
        "structured": {"id": "A-1"},
        "is_error": False,
    }
    assert server.methods() == ["initialize", "notifications/initialized", "tools/call"]
    init, init_request = server.requests[0]
    assert init["params"]["protocolVersion"] == "2025-06-18"
    assert init["params"]["clientInfo"]["name"] == "Aedrova"
    assert init_request.headers["authorization"] == "Bearer secret-token"
    accept = init_request.headers["accept"]
    assert "application/json" in accept and "text/event-stream" in accept
    assert "id" not in server.requests[1][0]
    _, call_request = server.requests[2]
    assert call_request.headers["mcp-protocol-version"] == "2025-06-18"


def test_initialize_runs_once_per_client():
    mcp, server = make(lambda message, request: ok(message, {"content": []}))
    mcp.call("a", {})
    mcp.call("b", {})
    assert server.methods().count("initialize") == 1
    assert server.methods().count("notifications/initialized") == 1


def test_sse_response_with_notification_before_result():
    def reply(message, request):
        events = [
            {"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progress": 1}},
            {"jsonrpc": "2.0", "id": message["id"] + 1000, "result": {"wrong": True}},
            {
                "jsonrpc": "2.0",
                "id": message["id"],
                "result": {"content": [{"type": "text", "text": "streamed"}], "isError": True},
            },
        ]
        body = "".join(
            f"event: message\nid: {index}\ndata: {json.dumps(event)}\n\n"
            for index, event in enumerate(events)
        )
        return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})

    mcp, _ = make(reply)
    result = mcp.call("x", {})
    assert result == {
        "content": [{"type": "text", "text": "streamed"}],
        "structured": None,
        "is_error": True,
    }


def test_sse_data_split_over_lines():
    def reply(message, request):
        text = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": {"content": []}})
        half = len(text) // 2
        body = ": keepalive\n\ndata: " + text[:half] + "\ndata: " + text[half:] + "\n\n"
        return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})

    mcp, _ = make(reply)
    assert mcp.call("x", {})["content"] == []


def test_session_id_echoed_on_later_requests():
    mcp, server = make(lambda message, request: ok(message, {"content": []}))
    mcp.call("x", {})
    assert "mcp-session-id" not in server.requests[0][1].headers
    for _, request in server.requests[1:]:
        assert request.headers["mcp-session-id"] == "session-abc"


def test_list_tools_follows_cursor():
    pages = {
        None: ([{"name": "one"}], "c1"),
        "c1": ([{"name": "two"}], "c2"),
        "c2": ([{"name": "three"}], None),
    }

    def reply(message, request):
        assert message["method"] == "tools/list"
        cursor = (message.get("params") or {}).get("cursor")
        tools, after = pages[cursor]
        result = {"tools": tools}
        if after:
            result["nextCursor"] = after
        return ok(message, result)

    mcp, _ = make(reply)
    assert [tool["name"] for tool in mcp.list_tools()] == ["one", "two", "three"]


def test_list_tools_stops_after_five_pages():
    def reply(message, request):
        cursor = (message.get("params") or {}).get("cursor") or "0"
        return ok(message, {"tools": [{"name": "t" + cursor}], "nextCursor": str(int(cursor) + 1)})

    mcp, server = make(reply)
    assert len(mcp.list_tools()) == 5
    assert server.methods().count("tools/list") == 5


def test_unauthorized_needs_authorization():
    def handler(request):
        return httpx.Response(401, headers={"WWW-Authenticate": 'Bearer resource_metadata="x"'})

    mcp = McpClient(ENDPOINT, "t", httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(McpError, match="^Needs authorization$"):
        mcp.list_tools()


def test_unauthorized_after_initialize():
    mcp, _ = make(lambda message, request: httpx.Response(401))
    with pytest.raises(McpError, match="^Needs authorization$"):
        mcp.call("x", {})


def test_json_rpc_error_message_truncated():
    long = "Vendor says no. " + "x" * 400

    def reply(message, request):
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": -32602, "message": long},
            },
        )

    mcp, _ = make(reply)
    with pytest.raises(McpError) as caught:
        mcp.call("x", {})
    assert caught.value.detail == long[:300]


def test_oversize_body_refused():
    def reply(message, request):
        text = "y" * (513 * 1024)
        return ok(message, {"content": [{"type": "text", "text": text}]})

    mcp, _ = make(reply)
    with pytest.raises(McpError, match="too much data"):
        mcp.call("x", {})


def test_oversize_sse_body_refused():
    def reply(message, request):
        body = ("data: " + "z" * 1024 + "\n") * 600
        return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})

    mcp, _ = make(reply)
    with pytest.raises(McpError, match="too much data"):
        mcp.call("x", {})


def test_redirect_not_followed():
    def handler(request):
        return httpx.Response(307, headers={"Location": "https://elsewhere.test/mcp"})

    mcp = McpClient(
        ENDPOINT, "t", httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
    )
    with pytest.raises(McpError):
        mcp.list_tools()


def test_connection_failure_is_mcp_error():
    def handler(request):
        raise httpx.ConnectError("down")

    mcp = McpClient(ENDPOINT, "t", httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(McpError):
        mcp.list_tools()


def test_token_not_in_error_text():
    def reply(message, request):
        return httpx.Response(500, text="secret-token leaked")

    mcp, _ = make(reply)
    with pytest.raises(McpError) as caught:
        mcp.call("x", {})
    assert "secret-token" not in str(caught.value)


class FakeClock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        self.now += 1.0
        return self.now


def test_endless_keepalive_stream_hits_deadline():
    reads = []

    def keepalive():
        while True:
            reads.append(1)
            yield b": keepalive\n\n"

    def reply(message, request):
        return httpx.Response(
            200, content=keepalive(), headers={"Content-Type": "text/event-stream"}
        )

    server = Server(reply)
    client = httpx.Client(transport=httpx.MockTransport(server))
    mcp = McpClient(ENDPOINT, "t", client, clock=FakeClock())
    with pytest.raises(McpError, match="^The MCP server took too long to answer.$"):
        mcp.call("x", {})
    assert len(reads) < 100


@pytest.mark.parametrize("vendor_text", ["Reconnect now", "Needs authorization"])
def test_json_rpc_error_text_is_detail_never_the_message(vendor_text):
    from aedrova_site.bud_tools.http import VendorError

    def reply(message, request):
        return httpx.Response(
            200,
            json={
                "jsonrpc": "2.0",
                "id": message["id"],
                "error": {"code": 1, "message": vendor_text},
            },
        )

    mcp, _ = make(reply)
    for action in (lambda: mcp.call("x", {}), mcp.list_tools):
        with pytest.raises(McpError) as caught:
            action()
        assert isinstance(caught.value, VendorError)
        assert str(caught.value) == "The MCP server returned an error."
        assert caught.value.detail == vendor_text


def test_one_deadline_covers_a_whole_tool_listing():
    """Each request is quick alone; together they pass the 20 second listing deadline."""
    now = [0.0]
    timeouts = []

    def handler(request):
        timeouts.append(request.extensions["timeout"]["read"])
        now[0] += 9
        return Server(lambda message, request: ok(message, {"tools": []}))(request)

    client = httpx.Client(
        transport=httpx.MockTransport(handler), timeout=httpx.Timeout(12, connect=5)
    )
    mcp = McpClient(ENDPOINT, "t", client, clock=lambda: now[0])
    with pytest.raises(McpError, match="^The MCP server took too long to answer.$"):
        mcp.list_tools()
    assert all(t <= 12 for t in timeouts) and timeouts[-1] <= 20 - 18
