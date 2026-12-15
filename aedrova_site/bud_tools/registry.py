"""Which connected-app tools a Bud can really use, and why the rest are blocked.

One calling path for every tool, read or write:

    ts = toolset(connections, dot, user, session=..., run_token=...)
    tool, row = ts.resolve(function_name, arguments)  # picks the grant for "resource"
    clean = validate(tool, arguments)
    grant, token, _ = connections.access(row)  # the only place a token is decrypted
    with ts.client() as client:
        result = tool.run(client, token, grant["resource"], clean, key)
        # on resume, before running again:
        earlier = tool.find(client, token, grant["resource"], key, clean)

``find`` receives the same validated input as ``run`` (``input`` defaults to None for finds
that need only the key) so it can search narrowly, for example one customer's invoices.
The tools in a Toolset are bound copies: reads already carry the connections service and
grant they need, and the "resource" choice (present only when one provider has several
usable grants) is removed from the input before ``run`` sees it. Rows keep only the
encrypted secret; tokens exist only for the duration of a call.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace

import httpx

from aedrova_site.bud_providers import (
    CATALOG,
    META,
    connection_provider,
    fits,
    is_browser,
    is_google,
    mcp_setup,
)
from aedrova_site.bud_roles import role_for
from aedrova_site.store import Denied


@dataclass(frozen=True)
class Tool:
    name: str  # "notion.create_page"
    provider: str
    title: str
    description: str
    schema: dict  # JSON schema for input
    effect: str  # "read" | "write"
    risk: str  # "low" | "consequential"
    scopes: frozenset[str]
    run: Callable  # run(client, token, resource, input, key) -> dict
    verify: Callable | None  # verify(client, token, resource, result) -> bool
    find: Callable | None  # find(client, token, resource, key, input=None) -> dict | None
    review: bool = False  # waits on provider app review: always blocked, never offered
    # live(connections, row, client, memo) -> schema: the model-facing schema checked against
    # the provider's live definition (hosted MCP); raises Drift or Denied when not usable.
    live: Callable | None = None
    # risk_for(workspace, input) -> "low" | "consequential": the risk of this one call, decided
    # on the server (for example from the workspace's file list). Any other answer means ask.
    risk_for: Callable | None = None
    # propose(client, token, resource, input) -> (card, guard): what the approval shows and a
    # guard for run(..., guard=guard), which raises Stale when the item moved on since.
    propose: Callable | None = None


class Stale(Exception):
    """The item changed after its approval card was made; nothing was written."""


class Drift(Exception):
    """A vendor tool is missing from the live list or its schema hash changed."""

    def __init__(self, expected, actual):
        super().__init__("changed")
        self.expected, self.actual = expected, actual


_TOOLS: dict[str, Tool] = {}

# Providers whose write access comes from the app's configuration; their write tools are
# offered only while the owner has enabled that access.
WRITE_FLAGS = {
    "buffer": "buffer_bud_writes",
    "figma": "figma_bud_writes",
    "github": "github_bud_writes",
    "notion": "notion_bud_writes",
    "stripe": "stripe_bud_writes",
    "vercel": "vercel_bud_writes",
    "linear": "linear_bud_writes",
    "supabase": "supabase_bud_writes",
}


def register(tool):
    if tool.effect not in {"read", "write"} or tool.risk not in {"low", "consequential"}:
        raise ValueError("Unsupported tool effect or risk: " + tool.name)
    if tool.provider not in CATALOG or not tool.name.startswith(tool.provider + "."):
        raise ValueError("Tool name must start with its provider: " + tool.name)
    _TOOLS[tool.name] = tool
    return tool


def tools():
    return list(_TOOLS.values())


def function_name(name):
    return name.replace(".", "__")


def scopes(row):
    return frozenset((row.get("scopes") or "").split())


def offered(tool, config):
    """False for a write tool whose provider's write access is switched off, and for every
    Google tool while the Google flag is off. Google writes need only that main flag."""
    if is_google(tool.provider):
        return bool(getattr(config, "google_docs_enabled", False))
    flag = WRITE_FLAGS.get(tool.provider)
    return not (tool.effect == "write" and flag and not getattr(config, flag, False))


def actions(row, config=None):
    """ "none" without offered write tools, "reconnect" when their scopes were not granted.

    Tools waiting on provider review are left out: reconnecting cannot unlock them. While Bud
    tasks are off nothing can act, so there is never anything to reconnect for."""
    if not getattr(config, "bud_tasks_enabled", False):
        return "none"
    writes = [
        t
        for t in _TOOLS.values()
        if t.provider == row["provider"]
        and t.effect == "write"
        and not t.review
        and offered(t, config)
    ]
    if not writes:
        return "none"
    return "reconnect" if any(not t.scopes <= scopes(row) for t in writes) else "ready"


def _name(provider):
    return CATALOG[provider][0]


def _state(tool, row, now):
    """Return None when usable, else (reason, fix)."""
    name = _name(tool.provider)
    if row["expires"] <= now:
        return "expired", "Reconnect " + name + " in workspace apps"
    if row["status"] not in {"Connected", "Error"}:
        return "needs authorization", "Reconnect " + name + " in workspace apps"
    if not tool.scopes <= scopes(row):
        return "missing permission", "Reconnect " + name + " to allow actions"
    return None


@dataclass
class Toolset:
    connections: object
    available: list = field(default_factory=list)
    blocked: list = field(default_factory=list)
    # (name, home) of browser tools this Bud may open; never functions, never read here.
    browser: list = field(default_factory=list)
    # True when vendor tool lists were not fetched (``toolset(live=False)``): good for showing
    # which sources are ready, never for running a vendor tool.
    unchecked: bool = False

    def functions(self):
        seen, result = set(), []
        for tool, _ in self.available:
            name = function_name(tool.name)
            if name in seen:
                continue
            seen.add(name)
            result.append(
                {
                    "type": "function",
                    "name": name,
                    "description": tool.description,
                    "parameters": tool.schema,
                }
            )
        return result

    def resolve(self, name, input=None):
        """Return (tool, grant row) for a function call; Denied for anything not offered."""
        matches = [(tool, row) for tool, row in self.available if function_name(tool.name) == name]
        if self.unchecked:
            matches = [(tool, row) for tool, row in matches if tool.live is None]
        if not matches:
            raise Denied("This Bud cannot use the selected tool.")
        if len(matches) == 1:
            return matches[0]
        chosen = input.get("resource") if isinstance(input, dict) else None
        for tool, row in matches:
            if row["resource"] == chosen:
                return tool, row
        raise Denied("Choose one of this Bud's connected resources.")

    def client(self):
        """A fresh HTTP client for one tool call, using the connections' transport."""
        return httpx.Client(
            timeout=httpx.Timeout(12, connect=5),
            follow_redirects=False,
            trust_env=False,
            transport=getattr(self.connections, "transport", None),
        )


def _bound(call, connections, row, context):
    return call.bind(connections, row, context) if hasattr(call, "bind") else call


def _bind(tool, connections, row, context, resources):
    run = _bound(tool.run, connections, row, context)
    tool = replace(
        tool,
        verify=_bound(tool.verify, connections, row, context),
        find=_bound(tool.find, connections, row, context),
        risk_for=_bound(tool.risk_for, connections, row, context),
        propose=_bound(tool.propose, connections, row, context),
    )
    if len(resources) < 2:
        return replace(tool, run=run)
    schema = {
        **tool.schema,
        "properties": {
            **tool.schema.get("properties", {}),
            "resource": {"type": "string", "enum": resources},
        },
        "required": [*tool.schema.get("required", []), "resource"],
    }

    def chosen(client, token, resource, input, key, **extra):
        return run(client, token, resource, _without_resource(input), key, **extra)

    chosen.takes_mode = getattr(run, "takes_mode", False)

    find = tool.find
    if find is not None:

        def located(client, token, resource, key, input=None):
            return find(client, token, resource, key, _without_resource(input))

        tool = replace(tool, find=located)
    risk_for, propose = tool.risk_for, tool.propose
    if risk_for is not None:

        def judged(workspace, input):
            return risk_for(workspace, _without_resource(input))

        tool = replace(tool, risk_for=judged)
    if propose is not None:

        def proposed(client, token, resource, input):
            return propose(client, token, resource, _without_resource(input))

        tool = replace(tool, propose=proposed)
    return replace(tool, schema=schema, run=chosen)


def _without_resource(input):
    if not isinstance(input, dict):
        return input
    return {k: v for k, v in input.items() if k != "resource"}


APP_ONLY = "Web search is available in the app, not in background tasks yet."


def _background(connections, rows):
    """Split rows into those a background task can use and app-only live research grants.

    Live research (``openai_search``) runs on the person's app session and run token, which a
    background task does not have, so those grants are never offered there."""
    usable, app_only = [], []
    kind = getattr(connections, "grant_kind", None)
    for row in rows:
        app = row["provider"] == "search" and kind is not None and kind(row) == "openai_search"
        (app_only if app else usable).append(row)
    return usable, app_only


def _switched_off(connections, dot):
    """Providers this Bud has switched off for itself."""
    workspace = getattr(connections, "workspace", None)
    if workspace is None:
        return set()
    return workspace.off(dot["workspace_id"], dot["id"])


def _blocked(tool, reason, fix):
    return {"name": tool.name, "provider": tool.provider, "reason": reason, "fix": fix}


def _checked(tool, connections, rows, client, memo):
    """(usable rows, tool with the live schema, blocked entry) for a tool with ``live``."""
    name = _name(tool.provider)
    usable, schema, problem = [], None, None
    for row in rows:
        try:
            schema = tool.live(connections, row, client, memo)
        except Drift as drift:
            problem = problem or {
                **_blocked(tool, "changed by " + name + ", under review", DRIFT_FIX),
                "drift": {"tool": tool.name, "expected": drift.expected, "actual": drift.actual},
            }
            continue
        except Denied as error:
            if str(error) == "Needs authorization":
                entry = _blocked(
                    tool, "needs authorization", "Reconnect " + name + " in workspace apps"
                )
            else:
                entry = _blocked(tool, "temporarily unavailable", "Try again shortly")
            problem = problem or entry
            continue
        usable.append(row)
    if not usable:
        return [], tool, problem
    return usable, replace(tool, schema=schema), None


DRIFT_FIX = "Aedrova will update this tool"


def toolset(connections, dot, user, *, session=None, run_token=None, live=True):
    """Split every registered tool into available (bound to its grant) or blocked.

    Connections belong to the workspace; a Bud gets a provider's tools only when its role
    fits the provider and it has not switched the provider off. Without a session (the
    background worker) app-only live research is blocked.

    ``live=False`` never asks a vendor for its tool list: an MCP tool counts as available
    when its connection is usable. Web requests that only show readiness use it, so a slow
    vendor cannot hold them up; such a toolset never runs a vendor tool."""
    now = int(time.time())
    rows = sorted(connections.rows(dot, user, prune=False), key=lambda r: r["resource"])
    context = {"session": session, "run_token": run_token}
    result = Toolset(connections, unchecked=not live)
    config = getattr(getattr(connections, "dots", None), "config", None)
    role = role_for(dot.get("role"))
    off = _switched_off(connections, dot)
    memo = {}  # live tool lists fetched during this call, by connection
    for tool in _TOOLS.values():
        if not offered(tool, config):
            continue
        name = _name(tool.provider)
        if not fits(tool.provider, role):
            result.blocked.append(
                _blocked(tool, "not for this Bud", "Use a Bud whose role works with " + name)
            )
            continue
        if tool.provider in off:
            result.blocked.append(
                _blocked(
                    tool, "switched off for this Bud", "Switch " + name + " back on for this Bud"
                )
            )
            continue
        if mcp_setup(tool.provider, config):
            result.blocked.append(_blocked(tool, "being set up", name + " will be available soon"))
            continue
        if tool.review:
            result.blocked.append(
                {
                    "name": tool.name,
                    "provider": tool.provider,
                    "reason": "pending review",
                    "fix": "Publishing needs " + _name(tool.provider) + " app review (in progress)",
                }
            )
            continue
        candidates = [r for r in rows if r["provider"] == connection_provider(tool.provider)]
        if not candidates:
            result.blocked.append(
                {
                    "name": tool.name,
                    "provider": tool.provider,
                    "reason": "not connected",
                    "fix": "Connect " + _name(tool.provider) + " in workspace apps",
                }
            )
            continue
        if session is None:
            candidates, _ = _background(connections, candidates)
            if not candidates:
                result.blocked.append(
                    {
                        "name": tool.name,
                        "provider": tool.provider,
                        "reason": APP_ONLY,
                        "fix": "Ask for web research in the app",
                    }
                )
                continue
        states = [(_state(tool, row, now), row) for row in candidates]
        usable = [row for state, row in states if state is None]
        if usable and tool.live is not None and live:
            # Offered only when the vendor's live definition still matches the reviewed one.
            usable, tool, problem = _checked(tool, connections, usable, result.client, memo)
            if not usable:
                result.blocked.append(problem)
                continue
            if len(usable) > 1 and "resource" in (tool.schema.get("properties") or {}):
                # Never overwrite a vendor argument with Aedrova's choice of connection.
                result.blocked.append(
                    _blocked(tool, "conflicts with Aedrova's resource choice", DRIFT_FIX)
                )
                continue
        if usable:
            resources = [row["resource"] for row in usable]
            bound = {**context, "schema": tool.schema} if tool.live is not None else context
            for row in usable:
                result.available.append((_bind(tool, connections, row, bound, resources), row))
            continue
        reason, fix = states[0][0]
        result.blocked.append(
            {"name": tool.name, "provider": tool.provider, "reason": reason, "fix": fix}
        )
    result.browser = _browser_tools(rows, role, off, now)
    return result


def _browser_tools(rows, role, off, now):
    """Connected browser tools that fit the role and are on for this Bud, as (name, home).

    Names and homes come from the catalog, never from a stored row."""
    providers = {
        row["provider"]
        for row in rows
        if is_browser(row["provider"])
        and row["expires"] > now
        and row["status"] == "Connected"
        and fits(row["provider"], role)
        and row["provider"] not in off
    }
    return [(CATALOG[key][0], META[key].home) for key in CATALOG if key in providers]


_TYPES = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "null": lambda v: v is None,
}


def _check(schema, value, path):
    kind = schema.get("type")
    kinds = kind if isinstance(kind, list) else [kind] if kind else []
    if any(not isinstance(k, str) or k not in _TYPES for k in kinds):
        raise Denied("Tool input " + path + " has an unsupported type.")
    if kinds and not any(_TYPES[k](value) for k in kinds):
        raise Denied("Tool input " + path + " must be " + " or ".join(kinds) + ".")
    kind = next((k for k in kinds if _TYPES[k](value)), None)
    if "enum" in schema and value not in schema["enum"]:
        raise Denied("Tool input " + path + " is not an allowed value.")
    if "maxLength" in schema and isinstance(value, str) and len(value) > schema["maxLength"]:
        raise Denied("Tool input " + path + " is too long.")
    if "maximum" in schema and _TYPES["number"](value) and value > schema["maximum"]:
        raise Denied("Tool input " + path + " is too large.")
    if "minimum" in schema and _TYPES["number"](value) and value < schema["minimum"]:
        raise Denied("Tool input " + path + " is too small.")
    if kind == "array":
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            raise Denied("Tool input " + path + " has too many items.")
        for item in value:
            _check(schema.get("items", {}), item, path)
    if kind == "object":
        properties = schema.get("properties", {})
        extra = schema.get("additionalProperties")
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            raise Denied("Tool input " + path + " has too many fields.")
        for key in schema.get("required", []):
            if key not in value:
                raise Denied("Tool input is missing " + key + ".")
        for key, item in value.items():
            if key in properties:
                _check(properties[key], item, key)
            elif isinstance(extra, dict):
                _check({"type": "string", **schema.get("propertyNames", {})}, key, path)
                _check(extra, item, path + "." + key)
            else:
                raise Denied("Tool input has an unexpected field " + str(key) + ".")


def validate(tool, input):
    """Check model-supplied input against the tool's schema; raise Denied on mismatch."""
    _check({"type": "object", **tool.schema}, input, "input")
    return dict(input)
