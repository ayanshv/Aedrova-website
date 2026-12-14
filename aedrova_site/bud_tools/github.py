"""GitHub issue and pull request actions on the connected repository.

The repository comes from the grant ("owner/repository"); the host is fixed. Issue and
comment bodies end with ``<!-- aedrova:<key> -->`` so a resumed task can find its own earlier
write. ``find`` lists the repository's newest issues or comments instead of using the search
API, whose index can lag behind a write by minutes, which is exactly the resume window.
Labelling and closing set state, so repeating them is harmless and they need no marker.

Pull requests are issues to GitHub, so commenting on one reuses the issue-comment path. A
review request is idempotent: reviewers already requested are a success. A merge first reads
the pull request: one already merged is reported as merged (never merged twice), one closed
without merging is refused. The model must pass the head commit (``head_sha``) it read with
``read_pull_request``, which is the commit the approver agreed to merge: a pull request whose
head moved since then is refused before any merge request, and that commit is sent with the
merge so GitHub refuses one that moves in the last moment. Pull request text and file names are the
vendor's data, returned as read results like every other read.
"""

import re
from urllib.parse import quote

from aedrova_site.bud_tools.http import Uncertain, VendorError, checked_key, no_marker, send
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


ISSUE_MISSING = "GitHub could not find that issue in the connected repository."
PULL_MISSING = "GitHub could not find that pull request in the connected repository."


def _call(client, token, method, path, body=None, missing=ISSUE_MISSING, refused=None):
    return send(
        client,
        "GitHub",
        method,
        API + path,
        headers=_headers(token),
        body=body,
        missing=missing,
        refused=refused,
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


# ---------------------------------------------------------------- pull requests

PULL = {"type": "integer", "minimum": 1, "maximum": 10**9, "description": "Pull request number"}
PULL_LIST = 30
FILE_LIST = 100
BODY_LIMIT = 4000
REASON_LIMIT = 200
CLOSED_UNMERGED = "This pull request is closed without merging."
SHA = re.compile(r"[0-9a-f]{40}")
READ_FIRST = "Read the pull request first, then merge the commit you read."
CHANGED = "This pull request changed since it was read. Read it again before merging."


def _pull(client, token, resource, number):
    row = _call(
        client, token, "GET", _repo(resource) + "/pulls/" + str(int(number)), missing=PULL_MISSING
    )
    if not isinstance(row, dict):
        raise Denied("Unsupported GitHub response.")
    return row


def _login(row):
    user = row.get("user")
    return str(user.get("login")) if isinstance(user, dict) else None


def _ref_name(row, side):
    part = row.get(side)
    return str(part.get("ref")) if isinstance(part, dict) else None


def _head_sha(row):
    head = row.get("head")
    sha = head.get("sha") if isinstance(head, dict) else None
    return sha if isinstance(sha, str) else None


def _merged(row):
    return bool(row.get("merged") or row.get("merged_at"))


def _summary(row):
    try:
        return {
            "number": int(row["number"]),
            "title": str(row["title"]),
            "state": str(row["state"]),
            "merged": _merged(row),
            "draft": bool(row.get("draft")),
            "author": _login(row),
            "base": _ref_name(row, "base"),
            "head": _ref_name(row, "head"),
            "head_sha": _head_sha(row),
            "url": str(row["html_url"]),
            "updated": row.get("updated_at"),
        }
    except (KeyError, TypeError, ValueError):
        raise Denied("Unsupported GitHub response.") from None


def list_pull_requests(client, token, resource, input, key):
    state = input.get("state") or "open"
    rows = _call(
        client,
        token,
        "GET",
        _repo(resource) + f"/pulls?state={state}&sort=updated&direction=desc&per_page={PULL_LIST}",
    )
    if not isinstance(rows, list):
        raise Denied("Unsupported GitHub response.")
    return {"pull_requests": [_summary(r) for r in rows[:PULL_LIST] if isinstance(r, dict)]}


def _checks(client, token, resource, sha):
    """Counts of the head commit's check runs, or a note when they cannot be read."""
    if not isinstance(sha, str) or not sha.isalnum():
        return "Not available"
    try:
        answer = _call(
            client,
            token,
            "GET",
            _repo(resource) + "/commits/" + sha + "/check-runs?per_page=100",
        )
    except Denied:  # the app may lack Checks: Read; the rest of the read still stands
        return "Not available"
    runs = answer.get("check_runs") if isinstance(answer, dict) else None
    if not isinstance(runs, list):
        return "Not available"
    counts = {"total": answer.get("total_count", len(runs)), "passed": 0, "failed": 0}
    counts["pending"] = 0
    for run in runs:
        if not isinstance(run, dict):
            continue
        if run.get("status") != "completed":
            counts["pending"] += 1
        elif run.get("conclusion") in {"success", "neutral", "skipped"}:
            counts["passed"] += 1
        else:
            counts["failed"] += 1
    return counts


def read_pull_request(client, token, resource, input, key):
    row = _pull(client, token, resource, input["number"])
    files = _call(
        client,
        token,
        "GET",
        _repo(resource) + "/pulls/" + str(int(input["number"])) + f"/files?per_page={FILE_LIST}",
        missing=PULL_MISSING,
    )
    return {
        **_summary(row),
        "mergeable": row.get("mergeable"),
        "mergeable_state": row.get("mergeable_state"),
        "checks": _checks(client, token, resource, _head_sha(row)),
        "files": [
            {
                "name": f.get("filename"),
                "additions": f.get("additions"),
                "deletions": f.get("deletions"),
            }
            for f in (files if isinstance(files, list) else [])[:FILE_LIST]
            if isinstance(f, dict)
        ],
        "body": (row.get("body") or "")[:BODY_LIMIT],
    }


def _pull_result(row, key):
    try:
        return {
            "number": int(row["number"]),
            "url": str(row["html_url"]),
            "title": str(row["title"]),
            "key": key,
        }
    except (KeyError, TypeError, ValueError):
        raise Denied("Unsupported GitHub response.") from None


def open_pull_request(client, token, resource, input, key):
    no_marker(input["title"], input.get("body"))
    row = _call(
        client,
        token,
        "POST",
        _repo(resource) + "/pulls",
        {
            "title": input["title"],
            "head": input["head"],
            "base": input["base"],
            "body": (input.get("body") or "").rstrip() + "\n\n" + _marker(key),
            "draft": bool(input.get("draft")),
        },
    )
    return {**_pull_result(row, key), "title": input["title"]}


def verify_pull_request(client, token, resource, result):
    row = _pull(client, token, resource, result["number"])
    return row.get("title") == result["title"] and _marked(row.get("body"), result["key"])


def find_pull_request(client, token, resource, key, input=None):
    rows = _call(
        client,
        token,
        "GET",
        _repo(resource) + f"/pulls?state=all&sort=created&direction=desc&per_page={SCAN}",
    )
    for row in rows if isinstance(rows, list) else ():
        if isinstance(row, dict) and _marked(row.get("body"), key):
            return _pull_result(row, key)
    return None


def comment_pull_request(client, token, resource, input, key):
    _pull(client, token, resource, input["number"])  # a pull request, never a plain issue
    return comment(client, token, resource, {"issue": input["number"], "body": input["body"]}, key)


def _requested(client, token, resource, number):
    answer = _call(
        client,
        token,
        "GET",
        _repo(resource) + "/pulls/" + str(int(number)) + "/requested_reviewers",
        missing=PULL_MISSING,
    )
    users = answer.get("users") if isinstance(answer, dict) else None
    return {
        str(u.get("login")).lower()
        for u in (users if isinstance(users, list) else ())
        if isinstance(u, dict)
    }


def request_review(client, token, resource, input, key):
    checked_key(key)
    number = int(input["number"])
    already = _requested(client, token, resource, number)
    missing = [name for name in input["reviewers"] if name.lower() not in already]
    if missing:
        _call(
            client,
            token,
            "POST",
            _repo(resource) + "/pulls/" + str(number) + "/requested_reviewers",
            {"reviewers": missing},
            missing=PULL_MISSING,
        )
    return {"number": number, "reviewers": list(input["reviewers"])}


def verify_review(client, token, resource, result):
    requested = _requested(client, token, resource, result["number"])
    return {name.lower() for name in result["reviewers"]} <= requested


def find_review(client, token, resource, key, input=None):
    if not isinstance(input, dict) or not input.get("reviewers"):
        return None
    result = {"number": int(input["number"]), "reviewers": list(input["reviewers"])}
    return result if verify_review(client, token, resource, result) else None


def _merged_result(row):
    try:
        return {
            "number": int(row["number"]),
            "merged": True,
            "sha": row.get("merge_commit_sha"),
            "url": str(row["html_url"]),
        }
    except (KeyError, TypeError, ValueError):
        raise Denied("Unsupported GitHub response.") from None


def _cannot_merge(message):
    """GitHub's reason is vendor text: it reaches the model only as untrusted data."""
    reason = message.strip()[:REASON_LIMIT].rstrip()
    return VendorError("GitHub cannot merge this pull request.", reason)


def merge_pull_request(client, token, resource, input, key):
    checked_key(key)
    sha = input.get("sha")
    if not isinstance(sha, str) or not SHA.fullmatch(sha):
        raise Denied(READ_FIRST)
    row = _pull(client, token, resource, input["number"])
    if _merged(row):
        return _merged_result(row)
    if row.get("state") == "closed":
        raise Denied(CLOSED_UNMERGED)
    if _head_sha(row) != sha:
        raise Denied(CHANGED)
    answer = _call(
        client,
        token,
        "PUT",
        _repo(resource) + "/pulls/" + str(int(input["number"])) + "/merge",
        {"merge_method": input["method"], "sha": sha},
        missing=PULL_MISSING,
        refused={405: _cannot_merge, 409: _cannot_merge},
    )
    if not isinstance(answer, dict) or answer.get("merged") is not True:
        # GitHub accepted the request but did not say it merged: the outcome is unknown.
        raise Uncertain("GitHub did not answer clearly, so the result is unknown.")
    return {**_merged_result(row), "sha": answer.get("sha")}


def verify_merged(client, token, resource, result):
    return _merged(_pull(client, token, resource, result["number"]))


def find_merged(client, token, resource, key, input=None):
    if not isinstance(input, dict) or "number" not in input:
        return None
    row = _pull(client, token, resource, input["number"])
    return _merged_result(row) if _merged(row) else None


def _read(name, title, description, properties, run):
    return register(
        Tool(
            name="github." + name,
            provider="github",
            title=title,
            description=description,
            schema={"type": "object", "properties": properties, "required": []},
            effect="read",
            risk="low",
            scopes=frozenset(),
            run=run,
            verify=None,
            find=None,
        )
    )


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

_read(
    "list_pull_requests",
    "Pull requests",
    "List up to 30 pull requests in the connected GitHub repository, newest activity first.",
    {"state": {"type": "string", "enum": ["open", "closed", "all"]}},
    list_pull_requests,
)
register(
    Tool(
        name="github.read_pull_request",
        provider="github",
        title="Pull request",
        description="Read one pull request in the connected GitHub repository: its state, "
        "branches, checks, changed files and description.",
        schema={"type": "object", "properties": {"number": PULL}, "required": ["number"]},
        effect="read",
        risk="low",
        scopes=frozenset(),
        run=read_pull_request,
        verify=None,
        find=None,
    )
)
_tool(
    "open_pull_request",
    "Open pull request",
    "Open a pull request from an existing branch in the connected GitHub repository.",
    {
        "title": {"type": "string", "maxLength": 256},
        "head": {"type": "string", "maxLength": 255, "description": "Branch with the changes"},
        "base": {"type": "string", "maxLength": 255, "description": "Branch to merge into"},
        "body": {"type": "string", "maxLength": 20000},
        "draft": {"type": "boolean"},
    },
    ["title", "head", "base", "body"],
    open_pull_request,
    verify_pull_request,
    find_pull_request,
)
_tool(
    "comment_pull_request",
    "Comment on pull request",
    "Add a comment to a pull request in the connected GitHub repository.",
    {"number": PULL, "body": {"type": "string", "maxLength": 20000}},
    ["number", "body"],
    comment_pull_request,
    verify_comment,
    find_comment,
)
_tool(
    "request_review",
    "Request review",
    "Ask up to 10 people, by GitHub username, to review a pull request in the connected "
    "GitHub repository.",
    {
        "number": PULL,
        "reviewers": {
            "type": "array",
            "maxItems": 10,
            "items": {"type": "string", "maxLength": 39},
            "description": "GitHub usernames",
        },
    },
    ["number", "reviewers"],
    request_review,
    verify_review,
    find_review,
)
_tool(
    "merge_pull_request",
    "Merge pull request",
    "Merge a pull request in the connected GitHub repository by merge, squash or rebase. "
    "Read it with read_pull_request first and pass its head_sha as sha; a pull request that "
    "changed since then is refused.",
    {
        "number": PULL,
        "method": {"type": "string", "enum": ["merge", "squash", "rebase"]},
        "sha": {
            "type": "string",
            "minLength": 40,
            "maxLength": 40,
            "description": "head_sha from read_pull_request",
        },
    },
    ["number", "method", "sha"],
    merge_pull_request,
    verify_merged,
    find_merged,
    risk="consequential",
)
