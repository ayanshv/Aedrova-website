"""Buffer draft and publish actions inside the connected organization.

Reuses ``BufferAdapter`` for its fixed host, bounded GraphQL calls and identifier checks; the
organization is the grant's resource and every channel or post must belong to it. Posts are
public text with no hidden fields, so drafts carry no marker and have no ``find``: a repeated
draft is a harmless duplicate. Publishing first reads the post, so a resumed publish of a post
that is already sending is reported instead of repeated. Publishing is consequential.
"""

from aedrova_site.bud_tools.http import checked_key
from aedrova_site.bud_tools.registry import Tool, register
from aedrova_site.social.providers import BufferAdapter
from aedrova_site.store import Denied

WRITE = frozenset({"posts:write"})
PUBLISHED = {"sending", "sent", "published"}
RESULT = """... on PostActionSuccess { post { id channelId status } }
            ... on MutationError { message }"""


class _Buffer:
    """A BufferAdapter on the tool call's client that asks to reconnect on a 401."""

    def __init__(self, client):
        self.adapter = BufferAdapter(client=client)

    def __getattr__(self, name):
        call = getattr(self.adapter, name)

        def guarded(*args, **kwargs):
            try:
                return call(*args, **kwargs)
            except Denied as error:
                if str(error) == "Needs authorization":
                    raise Denied("Reconnect Buffer to allow actions.") from None
                raise

        return guarded


def _channel(buffer, token, resource, channel):
    for row in buffer.get_connected_accounts(token, resource):
        if row["id"] == channel:
            return row
    raise Denied("Choose a channel from the connected Buffer organization.")


def _post(buffer, token, resource, post_id):
    post_id = BufferAdapter.identifier({"id": post_id}, "id")
    row = buffer.get_post_status(token, post_id)
    channel = _channel(buffer, token, resource, row["channel_id"])
    return row, channel


def _row(data, field):
    result = data.get(field)
    post = result.get("post") if isinstance(result, dict) else None
    if not isinstance(post, dict):
        if isinstance(result, dict) and result.get("message"):
            raise Denied("Buffer rejected the post. Check the channel, format and posting limits.")
        raise Denied("Check Buffer before trying again; the result is unconfirmed.")
    return post


# ---------------------------------------------------------------- create_draft


def create_draft(client, token, resource, input, key):
    checked_key(key)
    buffer = _Buffer(client)
    channel = _channel(buffer, token, resource, input["channel"])
    data = buffer.query(
        token,
        "mutation Draft($input: CreatePostInput!) { createPost(input: $input) { " + RESULT + " } }",
        {
            "input": {
                "channelId": channel["id"],
                "text": input["text"],
                "schedulingType": "automatic",
                "mode": "addToQueue",
                "saveToDraft": True,
                "needsApproval": False,
                "source": "Aedrova",
            }
        },
        write=True,
    )
    row = _row(data, "createPost")
    if row.get("channelId") != channel["id"]:
        raise Denied("Check Buffer before trying again; the result is unconfirmed.")
    post_id = BufferAdapter.identifier(row, "id")
    return {"id": post_id, "channel": channel["id"], "status": "draft"}


def verify_draft(client, token, resource, result):
    row, _ = _post(_Buffer(client), token, resource, result["id"])
    return row["channel_id"] == result["channel"] and row["status"] == "draft"


# ---------------------------------------------------------------- publish


def publish(client, token, resource, input, key):
    checked_key(key)
    buffer = _Buffer(client)
    row, channel = _post(buffer, token, resource, input["draft_id"])
    if row["status"] in PUBLISHED:
        return {"id": row["id"], "channel": channel["id"], "status": row["status"]}
    if row["status"] != "draft":
        raise Denied("Only a Buffer draft can be published.")
    if not channel["can_publish"]:
        raise Denied("This Buffer channel cannot publish right now. Check it in Buffer.")
    data = buffer.query(
        token,
        "mutation Publish($input: PublishPostNowInput!) { publishPostNow(input: $input) { "
        + RESULT
        + " } }",
        {"input": {"id": row["id"]}},
        write=True,
    )
    sent = _row(data, "publishPostNow")
    if sent.get("id") != row["id"]:
        raise Denied("Check Buffer before trying again; the result is unconfirmed.")
    status = BufferAdapter.post_status(sent.get("status"))
    return {"id": row["id"], "channel": channel["id"], "status": status}


def verify_publish(client, token, resource, result):
    row, _ = _post(_Buffer(client), token, resource, result["id"])
    return row["channel_id"] == result["channel"] and row["status"] in PUBLISHED


register(
    Tool(
        name="buffer.create_draft",
        provider="buffer",
        title="Draft post",
        description="Save a post as a draft on a channel of the connected Buffer organization.",
        schema={
            "type": "object",
            "properties": {
                "channel": {"type": "string", "maxLength": 120, "description": "Channel id"},
                "text": {"type": "string", "maxLength": 10000},
            },
            "required": ["channel", "text"],
        },
        effect="write",
        risk="low",
        scopes=WRITE,
        run=create_draft,
        verify=verify_draft,
        find=None,
    )
)
register(
    Tool(
        name="buffer.publish",
        provider="buffer",
        title="Publish draft",
        description="Publish a Buffer draft from the connected organization now.",
        schema={
            "type": "object",
            "properties": {
                "draft_id": {"type": "string", "maxLength": 120, "description": "Buffer post id"}
            },
            "required": ["draft_id"],
        },
        effect="write",
        risk="consequential",
        scopes=WRITE,
        run=publish,
        verify=verify_publish,
        find=None,
    )
)
