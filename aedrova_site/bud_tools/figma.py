"""Figma comments on the connected design file.

The file is the grant's resource, never model input, and the host is fixed. Figma comments
have no hidden fields, so the message ends with a visible ``aedrova:<key>`` line; ``find``
reads the file's comments and matches that suffix. Needs ``file_comments:write`` to post and
``file_comments:read`` to read the comment back.
"""

from aedrova_site.bud_providers import validate_resource
from aedrova_site.bud_tools.http import checked_key, no_marker, send
from aedrova_site.bud_tools.registry import Tool, register
from aedrova_site.store import Denied

API = "https://api.figma.com/v1"


def _path(resource):
    if validate_resource("figma", resource) != resource:
        raise Denied("Choose a supported tool and resource.")
    return API + "/files/" + resource + "/comments"


def _call(client, token, method, resource, body=None):
    return send(
        client,
        "Figma",
        method,
        _path(resource),
        headers={"Authorization": "Bearer " + token},
        body=body,
        missing="Figma could not find the connected file.",
    )


def _marker(key):
    return "aedrova:" + checked_key(key)


def _marked(text, key):
    return isinstance(text, str) and text.rstrip().endswith("\n" + _marker(key))


def _result(row, resource, key):
    if not isinstance(row, dict) or not isinstance(row.get("id"), str) or not row["id"]:
        raise Denied("Unsupported Figma response.")
    return {"id": row["id"], "url": "https://www.figma.com/design/" + resource, "key": key}


def _comments(client, token, resource):
    rows = _call(client, token, "GET", resource)
    rows = rows.get("comments") if isinstance(rows, dict) else None
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def comment(client, token, resource, input, key):
    no_marker(input["message"])
    message = input["message"].rstrip() + "\n\n" + _marker(key)
    return _result(_call(client, token, "POST", resource, {"message": message}), resource, key)


def verify(client, token, resource, result):
    return any(
        row.get("id") == result["id"] and _marked(row.get("message"), result["key"])
        for row in _comments(client, token, resource)
    )


def find(client, token, resource, key, input=None):
    for row in _comments(client, token, resource):
        if _marked(row.get("message"), key):
            return _result(row, resource, key)
    return None


register(
    Tool(
        name="figma.comment",
        provider="figma",
        title="Comment on design",
        description="Leave a comment on the connected Figma file.",
        schema={
            "type": "object",
            "properties": {"message": {"type": "string", "maxLength": 5000}},
            "required": ["message"],
        },
        effect="write",
        risk="low",
        scopes=frozenset({"file_comments:read", "file_comments:write"}),
        run=comment,
        verify=verify,
        find=find,
    )
)
