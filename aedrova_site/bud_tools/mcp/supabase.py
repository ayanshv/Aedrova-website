"""Supabase through its hosted MCP server, pinned to one project: reviewed tools and hashes.

Pinned hashes are provisional (built from public docs, not a live tools/list). Re-pin from a
live connection before turning on AEDROVA_SUPABASE_BUD_WRITES.

To re-pin: connect a test Supabase project, call ``mapping.pin("supabase", client)`` with a
signed-in ``McpClient`` for ``endpoint(row, config)`` with writes on, save the vendor tool
definitions to ``tests/fixtures/mcp/supabase_tools.json`` and copy each hash below after
reviewing the schema. A wrong pin fails safe: the tool shows "changed by Supabase, under
review" until re-pinned.

Every connection is one project: the endpoint carries ``project_ref``, so Supabase leaves
out its account tools and ``project_id`` from every schema. While Supabase writes are off the
endpoint also carries ``read_only=true``, so Supabase itself refuses writes and runs SQL as a
read-only user. ``execute_sql``, ``deploy_edge_function``, branch tools and project
management are left unmapped. ``list_projects`` is used only by ``projects``, the project
picker after sign-in, on the account endpoint; it is never offered to Buds. Logs,
advisors and every other result are vendor data, returned as untrusted text.
"""

import json
import re
from urllib.parse import urlencode

from aedrova_site.bud_tools.mcp.auth import MCP_ENDPOINTS
from aedrova_site.bud_tools.mcp.client import McpClient
from aedrova_site.bud_tools.mcp.mapping import McpTool, register_vendor
from aedrova_site.store import Denied

PROVIDER = "supabase"
REF = re.compile(r"[a-z]{20}")
PROJECTS = 100
NAME = 160
UNLISTED = "Aedrova could not list your Supabase projects. Connect Supabase again."


def endpoint(row, config):
    """The MCP endpoint for one connection: its project, read-only while writes are off."""
    resource = row.get("resource") if isinstance(row, dict) else None
    if not isinstance(resource, str) or not REF.fullmatch(resource):
        raise Denied("Choose a Supabase project from your account.")
    query = {"project_ref": resource}
    if not getattr(config, "supabase_bud_writes", False):
        query["read_only"] = "true"
    return MCP_ENDPOINTS[PROVIDER] + "?" + urlencode(query)


def projects(token, client):
    """The signed-in account's projects as picker choices ``[{"id", "name"}]``, by name.

    Asked on the account endpoint (no ``project_ref``, read-only). Projects without a usable
    20-letter ref are left out."""
    url = MCP_ENDPOINTS[PROVIDER] + "?" + urlencode({"read_only": "true"})
    try:
        answer = McpClient(url, token, client).call("list_projects", {})
    except Denied:  # the reason may carry vendor text; the member needs only this
        raise Denied(UNLISTED) from None
    if answer["is_error"]:
        raise Denied(UNLISTED)
    listed = (answer["structured"] or {}).get("projects")
    if listed is None:
        text = "".join(
            item.get("text", "")
            for item in answer["content"]
            if isinstance(item, dict) and item.get("type") == "text"
        )
        try:
            listed = json.loads(text)
        except ValueError:
            raise Denied(UNLISTED) from None
        if isinstance(listed, dict):
            listed = listed.get("projects")
    if not isinstance(listed, list):
        raise Denied(UNLISTED)
    choices = {}
    for project in listed[:PROJECTS]:
        if not isinstance(project, dict):
            continue
        ref = project.get("ref", project.get("id"))
        if not isinstance(ref, str) or not REF.fullmatch(ref) or ref in choices:
            continue
        name = project.get("name")
        name = name.strip()[:NAME] if isinstance(name, str) and name.strip() else ref
        choices[ref] = {"id": ref, "name": name}
    return sorted(choices.values(), key=lambda row: row["name"].casefold())


def _read(vendor, title, description, pinned):
    return McpTool(
        vendor=vendor,
        name=vendor,
        title=title,
        description=description,
        effect="read",
        risk="low",
        schema_hash=pinned,
    )


TOOLS = [
    _read(
        "list_tables",
        "Tables",
        "List the tables in the connected Supabase project, optionally with columns and keys.",
        "7ad000f80957db25",
    ),
    _read(
        "list_extensions",
        "Extensions",
        "List the Postgres extensions in the connected Supabase project.",
        "a0be883aadadcf5e",
    ),
    _read(
        "list_migrations",
        "Migrations",
        "List the migrations applied to the connected Supabase project.",
        "a0be883aadadcf5e",
    ),
    _read(
        "get_logs",
        "Logs",
        "Read the last 24 hours of logs for one service of the connected Supabase project.",
        "17cfac808dfe63ac",
    ),
    _read(
        "get_advisors",
        "Advisors",
        "List security, performance or health notices for the connected Supabase project.",
        "07f0ff0147f6d019",
    ),
    _read(
        "list_edge_functions",
        "Edge Functions",
        "List the Edge Functions in the connected Supabase project.",
        "a0be883aadadcf5e",
    ),
    _read(
        "search_docs",
        "Docs",
        "Search the Supabase documentation.",
        "def51fb5d377b1df",
    ),
    McpTool(
        vendor="apply_migration",
        name="apply_migration",
        title="Apply migration",
        description="Apply a named SQL migration to the connected Supabase project.",
        effect="write",
        # Changes the schema of a live database and can drop tables or data.
        risk="consequential",
        schema_hash="a0ac442895c4c223",
    ),
]

register_vendor(PROVIDER, endpoint, TOOLS)
