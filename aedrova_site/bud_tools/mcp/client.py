"""A small synchronous MCP client over Streamable HTTP.

Builder's call: an in-house sync client instead of the async ``mcp`` SDK, because the tool
registry and the Bud loop are synchronous. The caller supplies the ``httpx.Client`` (from
``Toolset.client()``: no redirects, no proxy environment, 12 s timeout). The bearer token and
request or response bodies are never logged or put in error text.
"""

import json
import time

import httpx

from aedrova_site.bud_tools.http import NOT_SENT, VendorError
from aedrova_site.store import Denied

PROTOCOL_VERSION = "2025-06-18"
CLIENT_INFO = {"name": "Aedrova", "version": "1.0"}
LIMIT = 512 * 1024
# Total seconds one request may take; httpx's read timeout applies per read only.
DEADLINE = 30
# Total seconds one tool listing may take, handshake included; it runs inside web requests.
LIST_DEADLINE = 20
MESSAGE_LIMIT = 300
MAX_PAGES = 5
ACCEPT = "application/json, text/event-stream"


class McpError(Denied):
    """The MCP server refused, failed or answered in a way Aedrova cannot use."""


class McpVendorError(McpError, VendorError):
    """A JSON-RPC error from the server: a fixed message, the server's own text as detail."""


class Unclear(McpError):
    """The request reached the server but no clear answer came back (a 5xx, a timeout, a
    dropped or unreadable reply): a change it asked for may have been made."""


class McpClient:
    def __init__(self, endpoint: str, token: str, client: httpx.Client, *, clock=time.monotonic):
        self._endpoint = endpoint
        self._token = token
        self._client = client
        self._session = None
        self._version = None
        self._next_id = 0
        self._clock = clock
        self._until = None  # the end of the current run's total deadline, if one is set

    def list_tools(self) -> list[dict]:
        """Every tool the server offers, following ``nextCursor`` for at most five pages."""
        tools = []
        cursor = None
        self._until = self._clock() + LIST_DEADLINE  # one deadline for the whole listing
        try:
            for _ in range(MAX_PAGES):
                params = {"cursor": cursor} if cursor else {}
                result = self._request("tools/list", params)
                page = result.get("tools")
                if not isinstance(page, list):
                    raise McpError("The MCP server sent an unusable tool list.")
                tools.extend(tool for tool in page if isinstance(tool, dict))
                cursor = result.get("nextCursor")
                if not isinstance(cursor, str) or not cursor:
                    break
        finally:
            self._until = None
        return tools

    def call(self, name: str, arguments: dict) -> dict:
        """Run one tool; returns ``{"content", "structured", "is_error"}``.

        Only a failure of the ``tools/call`` request itself is ``Unclear``; one during the
        handshake means the tool never ran."""
        try:
            self._initialize()
        except Unclear as error:
            raise McpError(str(error)) from None
        result = self._send("tools/call", {"name": name, "arguments": arguments})
        content = result.get("content")
        structured = result.get("structuredContent")
        return {
            "content": content if isinstance(content, list) else [],
            "structured": structured if isinstance(structured, dict) else None,
            "is_error": result.get("isError") is True,
        }

    def _request(self, method, params):
        self._initialize()
        return self._send(method, params)

    def _initialize(self):
        if self._version is not None:
            return
        result = self._send(
            "initialize",
            {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": CLIENT_INFO,
            },
        )
        version = result.get("protocolVersion")
        self._version = version if isinstance(version, str) and version else PROTOCOL_VERSION
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, None)

    def _send(self, method, params):
        self._next_id += 1
        message = {"jsonrpc": "2.0", "id": self._next_id, "method": method, "params": params}
        reply = self._post(message, self._next_id)
        error = reply.get("error")
        if error is not None:
            text = error.get("message") if isinstance(error, dict) else None
            text = text.strip() if isinstance(text, str) else ""
            raise McpVendorError("The MCP server returned an error.", text[:MESSAGE_LIMIT])
        result = reply.get("result")
        if not isinstance(result, dict):
            raise Unclear("The MCP server sent an unusable answer.")
        return result

    def _headers(self):
        headers = {
            "Authorization": "Bearer " + self._token,
            "Accept": ACCEPT,
            "Content-Type": "application/json",
        }
        if self._session:
            headers["Mcp-Session-Id"] = self._session
        if self._version:
            headers["MCP-Protocol-Version"] = self._version
        return headers

    def _post(self, message, expect):
        """POST one JSON-RPC message; returns the matching reply, or ``{}`` for a notification."""
        now = self._clock()
        deadline = now + DEADLINE
        extra = {}
        if self._until is not None:
            deadline = min(deadline, self._until)
            if now >= deadline:
                raise Unclear("The MCP server took too long to answer.")
            extra["timeout"] = _within(self._client.timeout, deadline - now)
        try:
            with self._client.stream(
                "POST", self._endpoint, headers=self._headers(), json=message, **extra
            ) as response:
                status = response.status_code
                if status == 401:
                    raise McpError("Needs authorization")
                if status == 429:
                    raise McpError("The MCP server rate limit was reached. Try again later.")
                if status >= 500:
                    raise Unclear(f"The MCP server returned an error (HTTP {status}).")
                if not 200 <= status < 300:
                    raise McpError(f"The MCP server returned an error (HTTP {status}).")
                session = response.headers.get("mcp-session-id")
                if session and message.get("method") == "initialize":
                    self._session = session
                if expect is None:
                    return {}
                kind = response.headers.get("content-type", "").split(";")[0].strip().lower()
                if kind == "text/event-stream":
                    return _from_stream(_capped(response, deadline, self._clock), expect)
                return _from_json(_capped(response, deadline, self._clock), expect)
        except McpError:
            raise
        except NOT_SENT:
            raise McpError("The MCP server is temporarily unavailable. Retry shortly.") from None
        except (httpx.HTTPError, ValueError):
            raise Unclear("The MCP server is temporarily unavailable. Retry shortly.") from None


def _within(timeout, seconds):
    """The client's timeouts, none longer than ``seconds``."""

    def cap(value):
        return seconds if value is None else min(value, seconds)

    return httpx.Timeout(
        connect=cap(timeout.connect),
        read=cap(timeout.read),
        write=cap(timeout.write),
        pool=cap(timeout.pool),
    )


def _capped(response, deadline, clock):
    received = 0
    for block in response.iter_bytes():
        if clock() > deadline:
            raise Unclear("The MCP server took too long to answer.")
        received += len(block)
        if received > LIMIT:
            raise Unclear("The MCP server returned too much data.")
        yield block


def _from_json(blocks, expect):
    body = b"".join(blocks)
    reply = _match(json.loads(body), expect)
    if reply is None:
        raise Unclear("The MCP server sent an unusable answer.")
    return reply


def _from_stream(blocks, expect):
    """Read SSE events until the JSON-RPC reply with id ``expect`` arrives."""
    buffer = b""
    data = []
    for block in blocks:
        buffer += block
        while True:
            end = buffer.find(b"\n")
            if end < 0:
                break
            line = buffer[:end].rstrip(b"\r").decode("utf-8")
            buffer = buffer[end + 1 :]
            if line == "":
                reply = _event(data, expect)
                data = []
                if reply is not None:
                    return reply
            elif line.startswith("data:"):
                value = line[5:]
                data.append(value[1:] if value.startswith(" ") else value)
    if buffer:
        line = buffer.rstrip(b"\r").decode("utf-8")
        if line.startswith("data:"):
            value = line[5:]
            data.append(value[1:] if value.startswith(" ") else value)
    reply = _event(data, expect)
    if reply is None:
        raise Unclear("The MCP server ended the stream without an answer.")
    return reply


def _event(data, expect):
    if not data:
        return None
    try:
        payload = json.loads("\n".join(data))
    except ValueError:
        return None
    return _match(payload, expect)


def _match(payload, expect):
    """The reply with id ``expect`` from one message or a batch, else None."""
    messages = payload if isinstance(payload, list) else [payload]
    for message in messages:
        if (
            isinstance(message, dict)
            and message.get("id") == expect
            and ("result" in message or "error" in message)
        ):
            return message
    return None
