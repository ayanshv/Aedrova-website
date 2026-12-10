"""Linear through its hosted MCP server: the reviewed tools and their pinned schema hashes.

Pinned hashes are provisional (built from public docs, not a live tools/list). Re-pin from a
live connection before turning on AEDROVA_LINEAR_BUD_WRITES.

To re-pin: connect a test Linear workspace, call ``mapping.pin("linear", client)`` with a
signed-in ``McpClient``, save the vendor tool definitions to
``tests/fixtures/mcp/linear_tools.json`` and copy each hash below after reviewing the schema.
A wrong pin fails safe: the tool shows "changed by Linear, under review" until re-pinned.

Linear's one ``save_issue`` tool creates or updates; Aedrova splits it into ``create_issue``
(no ``id``) and ``update_issue`` (``id`` required), and offers ``save_comment`` only to add a
comment, never to edit one. Tools that delete or archive are left unmapped.
"""

from aedrova_site.bud_tools.mcp.auth import MCP_ENDPOINTS
from aedrova_site.bud_tools.mcp.mapping import McpTool, register_vendor

PROVIDER = "linear"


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
        "list_teams",
        "Teams",
        "List the teams in the connected Linear workspace.",
        "4a746fb3434418bd",
    ),
    _read(
        "list_projects",
        "Projects",
        "List Linear projects, filtered by team, state or text.",
        "40ba5553d238018c",
    ),
    _read(
        "list_issues",
        "Issues",
        "List Linear issues, filtered by team, project, state, assignee or text.",
        "1e9a2b7ee6263112",
    ),
    _read(
        "get_issue",
        "Issue",
        "Read one Linear issue by its ID or identifier, such as ENG-12.",
        "65e5b828a9f9b556",
    ),
    _read(
        "list_comments",
        "Comments",
        "List the comments on a Linear issue or project.",
        "5d535bda60ee9b6b",
    ),
    _read(
        "list_issue_statuses",
        "Issue statuses",
        "List the issue statuses of a Linear team.",
        "9e25c0d13f37b8f8",
    ),
    McpTool(
        vendor="save_issue",
        name="create_issue",
        title="Create issue",
        description="Create a Linear issue. Needs a title and a team.",
        effect="write",
        risk="low",
        schema_hash="4416879284d7608b",
        drop_args=("id", "patch", "removeLabels", "removeReleases"),
    ),
    McpTool(
        vendor="save_issue",
        name="update_issue",
        title="Update issue",
        description="Update a Linear issue by its ID or identifier.",
        effect="write",
        # Can set an issue done or canceled, or mark it a duplicate: that closes others' work.
        risk="consequential",
        schema_hash="4416879284d7608b",
        drop_args=("template", "patch"),
        require_args=("id",),
    ),
    McpTool(
        vendor="save_comment",
        name="create_comment",
        title="Comment",
        description="Add a comment to a Linear issue or project.",
        effect="write",
        risk="low",
        schema_hash="1ec32571139594c1",
        drop_args=("id",),
    ),
]

register_vendor(PROVIDER, MCP_ENDPOINTS[PROVIDER], TOOLS)
