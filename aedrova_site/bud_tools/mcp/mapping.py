"""Hosted MCP vendor tools: a reviewed mapping per vendor with pinned input-schema hashes.

Only mapped vendor tools are registered. At toolset time each one is offered only when the
vendor's live tool list still has it with exactly the reviewed input schema (same hash); the
model then sees that live schema. A missing or changed tool is blocked as drift until a
maintainer reviews it and updates the pin. Unmapped vendor tools are never kept or shown.

Live tool lists are cached for ten minutes per workspace connection, and the cache entry is
dropped when the connection's secret changes (a reconnect or a refreshed token) or its
endpoint does (an endpoint built per connection can depend on a write flag). Every tool
call opens its own MCP session over the caller's HTTP client. Results are untrusted text,
capped at 12,000 characters.
"""

import hashlib
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from sqlalchemy import text

from aedrova_site.bud_providers import CATALOG
from aedrova_site.bud_tools.http import Uncertain
from aedrova_site.bud_tools.mcp.client import McpClient, McpError, McpVendorError, Unclear
from aedrova_site.bud_tools.registry import WRITE_FLAGS, Drift, Tool, register
from aedrova_site.store import Denied

TTL = 600
FAILED_TTL = 60  # a vendor that failed is not asked again for a minute, unless reconnected
LOG = logging.getLogger("aedrova.bud_tools.mcp")
RESULT_LIMIT = 12_000
CUT = " (cut short)"
# Placeholder until the live schema replaces it at toolset time; never offered as is.
PENDING = {"type": "object", "properties": {}, "required": []}
SHOWN = frozenset({"image", "audio", "resource", "resource_link"})

clock = time.monotonic
# (workspace, connection id) -> (secret digest, expires at, {vendor tool name: input schema}
# or the Denied a failed listing raised)
_LIVE: dict[tuple, tuple[str, float, dict | Denied]] = {}
_lock = threading.Lock()
# provider -> its endpoint: a URL, or a callable (row, config) -> URL for one connection
_ENDPOINTS: dict[str, str | Callable[[dict, object], str]] = {}


@dataclass(frozen=True)
class McpTool:
    vendor: str  # the vendor's tool name in tools/list and tools/call
    name: str  # Aedrova's name; the registry name is provider + "." + name
    title: str
    description: str
    effect: str
    risk: str
    schema_hash: str
    drop_args: tuple[str, ...] = ()  # vendor arguments the model never sees or sets
    # Vendor arguments the model must set though the vendor's schema leaves them optional,
    # so one vendor tool can back a narrower Aedrova tool (an update that needs an id).
    require_args: tuple[str, ...] = ()


def schema_hash(input_schema: dict) -> str:
    text = json.dumps(input_schema, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def pin(provider: str, client) -> dict[str, str]:
    """Maintainers: the hash of every tool the vendor offers now, by vendor tool name.

    ``client`` is a signed-in ``McpClient`` for the provider's endpoint."""
    if provider not in CATALOG:
        raise ValueError("Unknown provider: " + provider)
    return {
        tool["name"]: schema_hash(tool["inputSchema"])
        for tool in client.list_tools()
        if isinstance(tool.get("name"), str) and isinstance(tool.get("inputSchema"), dict)
    }


def _config(connections):
    return getattr(getattr(connections, "dots", None), "config", None)


def _endpoint(endpoint, row, config):
    return endpoint(row, config) if callable(endpoint) else endpoint


def endpoint_for(provider: str, row: dict, config) -> str:
    """The MCP endpoint one connection of a registered vendor uses."""
    try:
        endpoint = _ENDPOINTS[provider]
    except KeyError:
        raise Denied("Choose a supported tool and resource.") from None
    return _endpoint(endpoint, row, config)


def _digest(secret, endpoint=""):
    return hashlib.sha256((str(secret) + "\n" + endpoint).encode()).hexdigest()


def _fetch(endpoint, wanted, connections, row, client):
    """Mapped vendor tool name -> live input schema, cached per workspace connection.

    A failure is cached for a minute under the same key, so a vendor that is down is not
    asked on every toolset; a reconnect (a new secret) asks again at once."""
    key = (row.get("workspace"), row["id"])
    now = clock()
    url = _endpoint(endpoint, row, _config(connections))
    with _lock:
        entry = _LIVE.get(key)
    if entry and entry[0] == _digest(row["secret"], url) and entry[1] > now:
        if isinstance(entry[2], Denied):
            raise entry[2]
        return entry[2]
    try:
        return _list(url, wanted, connections, row, client, key, now)
    except Denied as error:
        failure = error
    except Exception as error:  # one vendor's failure must never break the whole toolset
        LOG.warning("MCP tool list failed: %s", type(error).__name__)
        failure = Denied(CATALOG[row["provider"]][0] + " is temporarily unavailable.")
    with _lock:
        _LIVE[key] = (_digest(row["secret"], url), now + FAILED_TTL, failure)
    raise failure


def _list(url, wanted, connections, row, client, key, now):
    grant, token, _ = connections.access(row)
    try:
        with client() as http:
            listed = McpClient(url, token, http).list_tools()
    except McpError as error:
        if str(error) == "Needs authorization":  # the vendor answered 401
            _needs_authorization(connections, grant)
        raise
    found = {}
    for tool in listed:
        name = tool.get("name")
        if isinstance(name, str) and name in wanted:
            # A name listed twice is ambiguous: treat it as changed.
            found[name] = None if name in found else tool.get("inputSchema")
    with _lock:
        _LIVE[key] = (_digest(grant.get("secret", row["secret"]), url), now + TTL, found)
    return found


def _needs_authorization(connections, grant):
    """Show the connection as needing authorization, in its own workspace only, unless a
    member has reconnected it since."""
    with connections.store.tx() as db:
        db.execute(
            text(
                "UPDATE workspace_connections SET status='Needs authorization' "
                "WHERE id=:i AND workspace=:w AND secret=:s"
            ),
            {"i": grant["id"], "w": grant["workspace"], "s": grant["secret"]},
        )


class _Live:
    """The registry's ``live`` check for one mapped tool."""

    def __init__(self, endpoint, wanted, spec):
        self.endpoint, self.wanted, self.spec = endpoint, wanted, spec

    def __call__(self, connections, row, client, memo):
        memo_key = ("mcp", row["id"])
        if memo_key not in memo:
            try:
                memo[memo_key] = _fetch(self.endpoint, self.wanted, connections, row, client)
            except Denied as error:
                memo[memo_key] = error
            except Exception as error:
                LOG.warning("MCP tool list failed: %s", type(error).__name__)
                memo[memo_key] = Denied(
                    CATALOG[row["provider"]][0] + " is temporarily unavailable."
                )
        found = memo[memo_key]
        if isinstance(found, Denied):
            raise found
        schema = found.get(self.spec.vendor)
        actual = schema_hash(schema) if isinstance(schema, dict) else None
        if actual != self.spec.schema_hash:
            raise Drift(self.spec.schema_hash, actual)
        return _model_schema(schema, self.spec.drop_args, self.spec.require_args)


def _model_schema(schema, drop, require=()):
    schema = json.loads(json.dumps(schema))
    if require:  # the pinned hash already proves these are properties of the schema
        required = schema.get("required")
        required = list(required) if isinstance(required, list) else []
        schema["required"] = required + [k for k in require if k not in required]
    if drop:
        properties = schema.get("properties")
        if isinstance(properties, dict):
            schema["properties"] = {k: v for k, v in properties.items() if k not in drop}
        required = schema.get("required")
        if isinstance(required, list):
            schema["required"] = [k for k in required if k not in drop]
    return schema


class _Run:
    """Unbound MCP call; ``bind`` returns the five-argument callable every tool shares."""

    def __init__(self, provider, endpoint, spec):
        self.provider, self.endpoint, self.spec = provider, endpoint, spec

    def __call__(self, client, token, resource, input, key):
        raise Denied("This tool is not connected to a Bud yet.")

    def bind(self, connections, row, context):
        spec, provider = self.spec, self.provider

        # The live schema the registry checked; Aedrova's own "resource" choice is never sent
        # to a vendor whose schema does not define it.
        schema = (context or {}).get("schema") or {}
        drop = set(spec.drop_args)
        if "resource" not in (schema.get("properties") or {}):
            drop.add("resource")

        def run(client, token, resource, input, key):
            arguments = {k: v for k, v in (input or {}).items() if k not in drop}
            # Built per call, so a write flag switched off since the toolset applies at once.
            url = _endpoint(self.endpoint, row, _config(connections))
            mcp = McpClient(url, token, client)
            try:
                answer = mcp.call(spec.vendor, arguments)
            except McpVendorError as error:  # the vendor's text stays untrusted detail
                raise McpVendorError(
                    CATALOG[provider][0] + " returned an error.", error.detail
                ) from None
            except Unclear as error:
                if spec.effect == "write":
                    raise Uncertain(
                        CATALOG[provider][0] + " did not answer clearly, so the result is unknown."
                    ) from None
                raise McpError(str(error)) from None
            return _result(answer)

        return run


def _result(answer):
    parts = []
    for item in answer["content"]:
        if not isinstance(item, dict):
            continue
        kind = item.get("type")
        if kind == "text" and isinstance(item.get("text"), str):
            parts.append(item["text"])
        else:
            parts.append("[" + (kind if kind in SHOWN else "content") + " not shown]")
    if not any(p.strip() for p in parts) and answer["structured"] is not None:
        parts = [json.dumps(answer["structured"], ensure_ascii=False, default=str)]
    text = "\n".join(parts)
    if len(text) > RESULT_LIMIT:
        text = text[: RESULT_LIMIT - len(CUT)] + CUT
    return {"content": text, "is_error": answer["is_error"], "untrusted": True}


def _verify(client, token, resource, result):
    """Writes only: a write the vendor answered with an error is not confirmed. A read's
    error result goes back to the model as untrusted text."""
    return not result["is_error"]


def register_vendor(
    provider: str, endpoint: str | Callable[[dict, object], str], tools: list[McpTool]
) -> None:
    """Register one registry tool per reviewed mapping entry; write tools need a write flag.

    ``endpoint`` is the vendor's MCP URL, or a callable taking the connection row and the
    app's config that returns the URL for that connection."""
    if provider not in CATALOG:
        raise ValueError("Unknown provider: " + provider)
    if any(spec.effect == "write" for spec in tools) and provider not in WRITE_FLAGS:
        raise ValueError("MCP write tools need a write flag: " + provider)
    _ENDPOINTS[provider] = endpoint
    wanted = frozenset(spec.vendor for spec in tools)
    for spec in tools:
        register(
            Tool(
                name=provider + "." + spec.name,
                provider=provider,
                title=spec.title,
                description=spec.description,
                schema=PENDING,
                effect=spec.effect,
                risk=spec.risk,
                scopes=frozenset(),
                run=_Run(provider, endpoint, spec),
                verify=_verify if spec.effect == "write" else None,
                find=None,
                live=_Live(endpoint, wanted, spec),
            )
        )
