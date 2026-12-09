"""GitHub issue actions on the connected repository.

The repository comes from the grant ("owner/repository"); the host is fixed. Issue and
comment bodies end with ``<!-- aedrova:<key> -->`` so a resumed task can find its own earlier
write. ``find`` lists the repository's newest issues or comments instead of using the search
API, whose index can lag behind a write by minutes, which is exactly the resume window.
Labelling and closing set state, so repeating them is harmless and they need no marker.
"""

from urllib.parse import quote

from aedrova_site.bud_tools.http import checked_key, no_marker, send
from aedrova_site.bud_tools.registry import Tool, register
from aedrova_site.dots import resource as repository
from aedrova_site.store import Denied

API = "https://api.github.com"
WRITE = frozenset({"aedrova:write"})
ISSUE = {"type": "integer", "minimum": 1, "maximum": 10**9, "description": "Issue number"}
LABELS = {
    "type": "array",
    "maxItems": 20,
    "items": {"type": "string", "maxLength": 50},
    "description": "Existing label names",
}
SCAN = 50


def _headers(token):
    return {
        "Authorization": "Bearer " + token,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _call(client, token, method, path, body=None):
    return send(
        client,
        "GitHub",
        method,
        API + path,
        headers=_headers(token),
        body=body,
        missing="GitHub could not find that issue in the connected repository.",
    )


def _repo(resource):
    return "/repos/" + repository(resource)


def _marker(key):
    return "<!-- aedrova:" + checked_key(key) + " -->"


def _marked(text, key):
    return (text or "").rstrip().endswith(_marker(key))


def _issue_result(row, key):
    try:
        return {
            "number": int(row["number"]),
            "url": str(row["html_url"]),
            "title": str(row["title"]),
            "key": key,
        }
    except (KeyError, TypeError, ValueError):
        raise Denied("Unsupported GitHub response.") from None


def _comment_result(row, key):
    try:
        return {
            "id": int(row["id"]),
            "issue": int(str(row["issue_url"]).rsplit("/", 1)[-1]),
            "url": str(row["html_url"]),
            "key": key,
        }
    except (KeyError, TypeError, ValueError):
        raise Denied("Unsupported GitHub response.") from None


def _issue(client, token, resource, number):
    row = _call(client, token, "GET", _repo(resource) + "/issues/" + str(int(number)))
    if not isinstance(row, dict):
        raise Denied("Unsupported GitHub response.")
    return row


def _labels_exist(client, token, resource, labels):
    """Refuse unknown labels: GitHub would otherwise create them silently."""
    for name in labels or ():
        send(
            client,
            "GitHub",
            "GET",
            API + _repo(resource) + "/labels/" + quote(name, safe=""),
            headers=_headers(token),
            missing="GitHub has no label named " + name + " in the connected repository.",
        )


def _label_names(row):
    return {item.get("name") for item in row.get("labels", []) if isinstance(item, dict)}


# ---------------------------------------------------------------- create_issue


def create_issue(client, token, resource, input, key):
    no_marker(input["title"], input.get("body"))
    body = {
        "title": input["title"],
        "body": (input.get("body") or "").rstrip() + "\n\n" + _marker(key),
    }
    if input.get("labels"):
        _labels_exist(client, token, resource, input["labels"])
        body["labels"] = input["labels"]
    row = _call(client, token, "POST", _repo(resource) + "/issues", body)
    return {
        **_issue_result(row, key),
        "title": input["title"],
        "labels": list(input.get("labels") or ()),
    }


def verify_issue(client, token, resource, result):
    row = _issue(client, token, resource, result["number"])
    return (
        row.get("title") == result["title"]
        and _marked(row.get("body"), result["key"])
        and set(result.get("labels", ())) <= _label_names(row)
    )


def find_issue(client, token, resource, key, input=None):
    rows = _call(
        client,
        token,
        "GET",
        _repo(resource) + f"/issues?state=all&sort=created&direction=desc&per_page={SCAN}",
    )
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and "pull_request" not in row and _marked(row.get("body"), key):
            return _issue_result(row, key)
    return None


# ---------------------------------------------------------------- comment


def comment(client, token, resource, input, key):
    no_marker(input["body"])
    row = _call(
        client,
        token,
        "POST",
        _repo(resource) + "/issues/" + str(input["issue"]) + "/comments",
        {"body": input["body"].rstrip() + "\n\n" + _marker(key)},
    )
    return _comment_result(row, key)


def verify_comment(client, token, resource, result):
    row = _call(client, token, "GET", _repo(resource) + "/issues/comments/" + str(result["id"]))
    return (
        isinstance(row, dict)
        and str(row.get("issue_url", "")).endswith("/issues/" + str(int(result["issue"])))
        and _marked(row.get("body"), result["key"])
    )


def find_comment(client, token, resource, key, input=None):
    rows = _call(
        client,
        token,
        "GET",
        _repo(resource) + f"/issues/comments?sort=created&direction=desc&per_page={SCAN}",
    )
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and _marked(row.get("body"), key):
            return _comment_result(row, key)
    return None


# ---------------------------------------------------------------- label / close


def label(client, token, resource, input, key):
    checked_key(key)
    _labels_exist(client, token, resource, input["labels"])
    _call(
        client,
        token,
        "POST",
        _repo(resource) + "/issues/" + str(input["issue"]) + "/labels",
        {"labels": input["labels"]},
    )
    return {"issue": input["issue"], "labels": list(input["labels"])}


def verify_label(client, token, resource, result):
    row = _issue(client, token, resource, result["issue"])
    return set(result["labels"]) <= _label_names(row)


def close_issue(client, token, resource, input, key):
    checked_key(key)
    _call(
        client,
        token,
        "PATCH",
        _repo(resource) + "/issues/" + str(input["issue"]),
        {"state": "closed", "state_reason": input["reason"]},
    )
    return {"issue": input["issue"], "state": "closed", "reason": input["reason"]}


def verify_closed(client, token, resource, result):
    return _issue(client, token, resource, result["issue"]).get("state") == "closed"


def _tool(name, title, description, properties, required, run, verify, find, risk="low"):
    return register(
        Tool(
            name="github." + name,
            provider="github",
            title=title,
            description=description,
            schema={"type": "object", "properties": properties, "required": required},
            effect="write",
            risk=risk,
            scopes=WRITE,
            run=run,
            verify=verify,
            find=find,
        )
    )


_tool(
    "create_issue",
    "Create issue",
    "Open a new issue in the connected GitHub repository.",
    {
        "title": {"type": "string", "maxLength": 256},
        "body": {"type": "string", "maxLength": 20000},
        "labels": LABELS,
    },
    ["title", "body"],
    create_issue,
    verify_issue,
    find_issue,
)
_tool(
    "comment",
    "Comment on issue",
    "Add a comment to an issue or pull request in the connected GitHub repository.",
    {"issue": ISSUE, "body": {"type": "string", "maxLength": 20000}},
    ["issue", "body"],
    comment,
    verify_comment,
    find_comment,
)
_tool(
    "label",
    "Label issue",
    "Add existing labels to an issue in the connected GitHub repository.",
    {"issue": ISSUE, "labels": LABELS},
    ["issue", "labels"],
    label,
    verify_label,
    None,
)
_tool(
    "close_issue",
    "Close issue",
    "Close an issue in the connected GitHub repository as completed or not planned.",
    {"issue": ISSUE, "reason": {"type": "string", "enum": ["completed", "not_planned"]}},
    ["issue", "reason"],
    close_issue,
    verify_closed,
    None,
    risk="consequential",
)
