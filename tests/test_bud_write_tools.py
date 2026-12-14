"""Notion and GitHub write actions: exact requests, idempotency markers, read-back checks."""

import json
from uuid import uuid4

import httpx
import pytest
from test_bud_oauth import system as oauth_system  # noqa: F401
from test_dots import system as dot_system  # noqa: F401

from aedrova_site.bud_oauth import WRITE_SCOPE, grantable_scopes
from aedrova_site.bud_providers import connection_provider
from aedrova_site.bud_tools import tools, validate
from aedrova_site.config import Config
from aedrova_site.store import Denied

PAGE = str(uuid4())
NEW = str(uuid4())
KEY = "task-1:1"
MARKER_TEXT = "aedrova:" + KEY
GH_MARKER = "<!-- aedrova:" + KEY + " -->"
REPO = "owner/repo"


def tool(name):
    return next(t for t in tools() if t.name == name)


class Recorder:
    """A MockTransport that answers by (method, path) and keeps every request."""

    def __init__(self, routes):
        self.routes, self.seen = routes, []

    def __call__(self, request):
        self.seen.append(request)
        key = (request.method, request.url.raw_path.decode())
        if key not in self.routes:
            raise AssertionError("Unexpected request " + repr(key))
        answer = self.routes[key]
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))


def body(request):
    return json.loads(request.content)


def title_page(page_id, title):
    return {
        "object": "page",
        "id": page_id,
        "url": "https://www.notion.so/" + page_id.replace("-", ""),
        "in_trash": False,
        "parent": {"type": "page_id", "page_id": PAGE},
        "properties": {"title": {"type": "title", "title": [{"plain_text": title}]}},
    }


def marker_block(text=MARKER_TEXT):
    return {
        "object": "block",
        "type": "paragraph",
        "paragraph": {"rich_text": [{"plain_text": text}]},
    }


def children(*blocks):
    return {"results": list(blocks), "has_more": False, "next_cursor": None}


# ---------------------------------------------------------------- Notion


def test_notion_create_page_sends_marker_and_verifies():
    create = tool("notion.create_page")
    assert create.effect == "write" and create.risk == "low"
    assert create.scopes == frozenset({"aedrova:write"})
    markdown = "# Plan\nFirst line\n- one\n```\nprint(1)\n```"
    recorder = Recorder(
        {
            ("POST", "/v1/pages"): {"object": "page", "id": NEW, "url": "https://notion.so/x"},
            ("GET", "/v1/pages/" + NEW): title_page(NEW, "Launch"),
            ("GET", "/v1/blocks/" + NEW + "/children?page_size=100"): children(marker_block()),
        }
    )
    clean = validate(create, {"parent_id": PAGE, "title": "Launch", "markdown": markdown})
    with recorder.client() as client:
        result = create.run(client, "ntn-token", PAGE, clean, KEY)
        assert create.verify(client, "ntn-token", PAGE, result) is True
    post = recorder.seen[0]
    assert post.url.host == "api.notion.com"
    assert post.headers["Authorization"] == "Bearer ntn-token"
    assert post.headers["Notion-Version"] == "2026-03-11"
    assert body(post) == {
        "parent": {"type": "page_id", "page_id": PAGE},
        "properties": {"title": {"title": [{"type": "text", "text": {"content": "Launch"}}]}},
        "children": [
            {
                "object": "block",
                "type": "heading_1",
                "heading_1": {"rich_text": [{"type": "text", "text": {"content": "Plan"}}]},
            },
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {"rich_text": [{"type": "text", "text": {"content": "First line"}}]},
            },
            {
                "object": "block",
                "type": "bulleted_list_item",
                "bulleted_list_item": {"rich_text": [{"type": "text", "text": {"content": "one"}}]},
            },
            {
                "object": "block",
                "type": "code",
                "code": {
                    "rich_text": [{"type": "text", "text": {"content": "print(1)"}}],
                    "language": "plain text",
                },
            },
            {
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [
                        {
                            "type": "text",
                            "text": {"content": MARKER_TEXT},
                            "annotations": {"color": "gray"},
                        }
                    ]
                },
            },
        ],
    }
    assert result == {"id": NEW, "url": "https://notion.so/x", "title": "Launch", "key": KEY}

    missing = Recorder(
        {
            ("GET", "/v1/pages/" + NEW): title_page(NEW, "Launch"),
            ("GET", "/v1/blocks/" + NEW + "/children?page_size=100"): children(),
        }
    )
    with missing.client() as client:
        assert create.verify(client, "ntn-token", PAGE, result) is False
    renamed = Recorder({("GET", "/v1/pages/" + NEW): title_page(NEW, "Other")})
    with renamed.client() as client:
        assert create.verify(client, "ntn-token", PAGE, result) is False


def test_notion_find_returns_existing_page_for_key():
    create = tool("notion.create_page")
    other = str(uuid4())
    recorder = Recorder(
        {
            ("POST", "/v1/search"): {
                "results": [title_page(other, "Old"), title_page(NEW, "Launch")],
                "has_more": False,
            },
            ("GET", "/v1/blocks/" + other + "/children?page_size=100"): children(
                marker_block("aedrova:task-0:1")
            ),
            ("GET", "/v1/blocks/" + NEW + "/children?page_size=100"): children(marker_block()),
        }
    )
    with recorder.client() as client:
        found = create.find(client, "ntn-token", PAGE, KEY)
    assert found == {
        "id": NEW,
        "url": "https://www.notion.so/" + NEW.replace("-", ""),
        "title": "Launch",
        "key": KEY,
    }
    assert body(recorder.seen[0]) == {
        "filter": {"property": "object", "value": "page"},
        "sort": {"direction": "descending", "timestamp": "last_edited_time"},
        "page_size": 20,
    }
    nothing = Recorder({("POST", "/v1/search"): {"results": [], "has_more": False}})
    with nothing.client() as client:
        assert create.find(client, "ntn-token", PAGE, KEY) is None


def test_notion_markdown_blocks_are_at_most_2000_characters():
    create = tool("notion.create_page")
    recorder = Recorder({("POST", "/v1/pages"): {"id": NEW, "url": ""}})
    clean = validate(create, {"parent_id": PAGE, "title": "Long", "markdown": "x" * 4500})
    with recorder.client() as client:
        create.run(client, "t", PAGE, clean, KEY)
    blocks = body(recorder.seen[0])["children"][:-1]
    sizes = [len(b["paragraph"]["rich_text"][0]["text"]["content"]) for b in blocks]
    assert sizes == [2000, 2000, 500]


def test_notion_write_outside_connected_page_is_refused():
    create = tool("notion.create_page")
    stranger, inner = str(uuid4()), str(uuid4())
    recorder = Recorder(
        {
            ("GET", "/v1/pages/" + stranger): {
                "object": "page",
                "id": stranger,
                "parent": {"type": "workspace", "workspace": True},
            },
            ("GET", "/v1/pages/" + inner): {
                "object": "page",
                "id": inner,
                "parent": {"type": "page_id", "page_id": PAGE},
            },
            ("POST", "/v1/pages"): {"id": NEW, "url": ""},
        }
    )
    with recorder.client() as client:
        with pytest.raises(Denied, match="outside this Bud's connected Notion page"):
            create.run(
                client, "t", PAGE, {"parent_id": stranger, "title": "x", "markdown": ""}, KEY
            )
        assert [r.method for r in recorder.seen] == ["GET"]
        create.run(client, "t", PAGE, {"parent_id": inner, "title": "x", "markdown": ""}, KEY)
    assert body(recorder.seen[-1])["parent"] == {"type": "page_id", "page_id": inner}


def test_notion_append_marker_find_and_verify():
    append = tool("notion.append")
    recorder = Recorder(
        {
            ("PATCH", "/v1/blocks/" + PAGE + "/children"): {"results": [{"id": "b1"}]},
            ("GET", "/v1/blocks/" + PAGE + "/children?page_size=100"): {
                "results": [marker_block("unrelated")],
                "has_more": True,
                "next_cursor": "c2",
            },
            ("GET", "/v1/blocks/" + PAGE + "/children?page_size=100&start_cursor=c2"): children(
                marker_block()
            ),
            ("POST", "/v1/search"): {"results": [title_page(PAGE, "Home")], "has_more": False},
        }
    )
    with recorder.client() as client:
        result = append.run(client, "t", PAGE, {"page_id": PAGE, "markdown": "Done"}, KEY)
        assert result == {"id": PAGE, "title": None, "key": KEY}
        assert append.verify(client, "t", PAGE, result) is True
        assert append.find(client, "t", PAGE, KEY)["id"] == PAGE
    sent = body(recorder.seen[0])["children"]
    assert sent[0]["paragraph"]["rich_text"][0]["text"]["content"] == "Done"
    assert sent[-1]["paragraph"]["rich_text"][0]["text"]["content"] == MARKER_TEXT


def test_notion_update_properties_by_type_and_verify():
    update = tool("notion.update_properties")
    assert update.find is None  # setting the same values twice is harmless
    row = str(uuid4())
    before = {
        "object": "page",
        "id": row,
        "parent": {"type": "page_id", "page_id": PAGE},
        "properties": {
            "Name": {"type": "title", "title": []},
            "Status": {"type": "status", "status": None},
            "Points": {"type": "number", "number": None},
            "Done": {"type": "checkbox", "checkbox": False},
            "Tags": {"type": "multi_select", "multi_select": []},
        },
    }
    after = {
        **before,
        "properties": {
            "Name": {"type": "title", "title": [{"plain_text": "Ship"}]},
            "Status": {"type": "status", "status": {"name": "Doing"}},
            "Points": {"type": "number", "number": 3},
            "Done": {"type": "checkbox", "checkbox": True},
            "Tags": {"type": "multi_select", "multi_select": [{"name": "a"}, {"name": "b"}]},
        },
    }
    reads, seen = iter([before, after]), []

    def handler(request):
        seen.append(request)
        assert request.url.raw_path.decode() == "/v1/pages/" + row
        if request.method == "GET":
            return httpx.Response(200, json=next(reads))
        assert request.method == "PATCH"
        return httpx.Response(200, json={"id": row})

    properties = {"Name": "Ship", "Status": "Doing", "Points": "3", "Done": "true", "Tags": "a, b"}
    clean = validate(update, {"page_id": row, "properties": properties})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        result = update.run(client, "t", PAGE, clean, KEY)
        assert update.verify(client, "t", PAGE, result) is True
    assert [r.method for r in seen] == ["GET", "PATCH", "GET"]
    patch = seen[1]
    assert body(patch) == {
        "properties": {
            "Name": {"title": [{"type": "text", "text": {"content": "Ship"}}]},
            "Status": {"status": {"name": "Doing"}},
            "Points": {"number": 3},
            "Done": {"checkbox": True},
            "Tags": {"multi_select": [{"name": "a"}, {"name": "b"}]},
        }
    }


def test_notion_create_row_uses_the_single_data_source():
    create_row = tool("notion.create_row")
    database, source = str(uuid4()), str(uuid4())
    recorder = Recorder(
        {
            ("GET", "/v1/databases/" + database): {
                "object": "database",
                "id": database,
                "parent": {"type": "page_id", "page_id": PAGE},
                "data_sources": [{"id": source, "name": "Tasks"}],
            },
            ("GET", "/v1/data_sources/" + source): {
                "object": "data_source",
                "id": source,
                "properties": {"Name": {"type": "title"}, "Owner": {"type": "rich_text"}},
            },
            ("POST", "/v1/pages"): {"id": NEW, "url": "https://notion.so/row"},
        }
    )
    clean = validate(create_row, {"database_id": database, "properties": {"Name": "Fix login"}})
    with recorder.client() as client:
        result = create_row.run(client, "t", PAGE, clean, KEY)
    post = recorder.seen[-1]
    sent = body(post)
    assert sent["parent"] == {"type": "data_source_id", "data_source_id": source}
    assert sent["properties"] == {
        "Name": {"title": [{"type": "text", "text": {"content": "Fix login"}}]}
    }
    assert sent["children"][-1]["paragraph"]["rich_text"][0]["text"]["content"] == MARKER_TEXT
    assert result == {"id": NEW, "url": "https://notion.so/row", "title": "Fix login", "key": KEY}


def test_notion_unknown_property_is_refused():
    update = tool("notion.update_properties")
    row = str(uuid4())
    recorder = Recorder(
        {
            ("GET", "/v1/pages/" + row): {
                "object": "page",
                "id": row,
                "parent": {"type": "page_id", "page_id": PAGE},
                "properties": {"Files": {"type": "files", "files": []}},
            }
        }
    )
    with recorder.client() as client:
        with pytest.raises(Denied, match="Notion has no property named Missing"):
            update.run(client, "t", PAGE, {"page_id": row, "properties": {"Missing": "x"}}, KEY)
        with pytest.raises(Denied, match="cannot set the Notion property Files"):
            update.run(client, "t", PAGE, {"page_id": row, "properties": {"Files": "x"}}, KEY)


# ---------------------------------------------------------------- GitHub


def issue(number=7, title="Bug", body_text="Steps" + "\n\n" + GH_MARKER, state="open", **extra):
    return {
        "number": number,
        "html_url": "https://github.com/owner/repo/issues/" + str(number),
        "title": title,
        "body": body_text,
        "state": state,
        "labels": [{"name": "bug"}],
        **extra,
    }


def test_github_create_issue_marker_and_verify():
    create = tool("github.create_issue")
    assert create.effect == "write" and create.risk == "low"
    assert create.scopes == frozenset({"aedrova:write"})
    recorder = Recorder(
        {
            ("GET", "/repos/owner/repo/labels/bug"): {"name": "bug"},
            ("POST", "/repos/owner/repo/issues"): httpx.Response(201, json=issue()),
            ("GET", "/repos/owner/repo/issues/7"): issue(),
        }
    )
    clean = validate(create, {"title": "Bug", "body": "Steps", "labels": ["bug"]})
    with recorder.client() as client:
        result = create.run(client, "gh-token", REPO, clean, KEY)
        assert create.verify(client, "gh-token", REPO, result) is True
    post = recorder.seen[1]
    assert post.url.host == "api.github.com"
    assert post.headers["Authorization"] == "Bearer gh-token"
    assert post.headers["X-GitHub-Api-Version"] == "2022-11-28"
    assert body(post) == {"title": "Bug", "body": "Steps\n\n" + GH_MARKER, "labels": ["bug"]}
    assert result == {
        "number": 7,
        "url": "https://github.com/owner/repo/issues/7",
        "title": "Bug",
        "key": KEY,
        "labels": ["bug"],
    }
    edited = Recorder({("GET", "/repos/owner/repo/issues/7"): issue(body_text="Steps")})
    with edited.client() as client:
        assert create.verify(client, "gh-token", REPO, result) is False
    unlabelled = Recorder({("GET", "/repos/owner/repo/issues/7"): issue(labels=[])})
    with unlabelled.client() as client:
        assert create.verify(client, "gh-token", REPO, result) is False


def test_github_find_issue_by_marker_skips_pull_requests():
    create = tool("github.create_issue")
    recorder = Recorder(
        {
            (
                "GET",
                "/repos/owner/repo/issues?state=all&sort=created&direction=desc&per_page=50",
            ): [
                issue(number=9, pull_request={"url": "x"}),
                issue(number=8, body_text="no marker"),
                issue(number=7),
            ]
        }
    )
    with recorder.client() as client:
        assert create.find(client, "t", REPO, KEY) == {
            "number": 7,
            "url": "https://github.com/owner/repo/issues/7",
            "title": "Bug",
            "key": KEY,
        }
        assert create.find(client, "t", REPO, "task-2:1") is None


def test_github_comment_marker_find_and_verify():
    comment = tool("github.comment")
    made = {
        "id": 55,
        "html_url": "https://github.com/owner/repo/issues/7#issuecomment-55",
        "issue_url": "https://api.github.com/repos/owner/repo/issues/7",
        "body": "Looks good\n\n" + GH_MARKER,
    }
    recorder = Recorder(
        {
            ("POST", "/repos/owner/repo/issues/7/comments"): httpx.Response(201, json=made),
            ("GET", "/repos/owner/repo/issues/comments/55"): made,
            (
                "GET",
                "/repos/owner/repo/issues/comments?sort=created&direction=desc&per_page=50",
            ): [made],
        }
    )
    with recorder.client() as client:
        result = comment.run(client, "t", REPO, {"issue": 7, "body": "Looks good"}, KEY)
        assert comment.verify(client, "t", REPO, result) is True
        assert comment.find(client, "t", REPO, KEY) == result
        assert comment.verify(client, "t", REPO, {**result, "issue": 8}) is False
    assert body(recorder.seen[0]) == {"body": "Looks good\n\n" + GH_MARKER}
    assert result == {"id": 55, "issue": 7, "url": made["html_url"], "key": KEY}


def test_github_label_verifies_labels_present():
    label = tool("github.label")
    assert label.risk == "low" and label.find is None
    recorder = Recorder(
        {
            ("GET", "/repos/owner/repo/labels/bug"): {"name": "bug"},
            ("GET", "/repos/owner/repo/labels/needs%20design"): httpx.Response(404, json={}),
            ("POST", "/repos/owner/repo/issues/7/labels"): [{"name": "bug"}],
            ("GET", "/repos/owner/repo/issues/7"): issue(),
        }
    )
    with recorder.client() as client:
        result = label.run(client, "t", REPO, {"issue": 7, "labels": ["bug"]}, KEY)
        assert label.verify(client, "t", REPO, result) is True
        assert label.verify(client, "t", REPO, {**result, "labels": ["urgent"]}) is False
        assert body(recorder.seen[1]) == {"labels": ["bug"]}
        before = len(recorder.seen)
        with pytest.raises(Denied, match="no label named needs design"):
            label.run(client, "t", REPO, {"issue": 7, "labels": ["bug", "needs design"]}, KEY)
        assert all(r.method == "GET" for r in recorder.seen[before:])


def test_github_close_is_consequential():
    close = tool("github.close_issue")
    assert close.effect == "write" and close.risk == "consequential"
    assert close.schema["properties"]["reason"]["enum"] == ["completed", "not_planned"]
    recorder = Recorder(
        {
            ("PATCH", "/repos/owner/repo/issues/7"): issue(state="closed"),
            ("GET", "/repos/owner/repo/issues/7"): issue(state="closed"),
        }
    )
    with recorder.client() as client:
        result = close.run(client, "t", REPO, {"issue": 7, "reason": "completed"}, KEY)
        assert close.verify(client, "t", REPO, result) is True
    assert recorder.seen[0].method == "PATCH"
    assert body(recorder.seen[0]) == {"state": "closed", "state_reason": "completed"}
    reopened = Recorder({("GET", "/repos/owner/repo/issues/7"): issue(state="open")})
    with reopened.client() as client:
        assert close.verify(client, "t", REPO, result) is False


def test_provider_403_maps_to_missing_permission():
    denied = Recorder(
        {("POST", "/repos/owner/repo/issues"): httpx.Response(403, json={"message": "no"})}
    )
    with denied.client() as client:
        with pytest.raises(Denied, match="Reconnect GitHub to allow actions"):
            tool("github.create_issue").run(client, "t", REPO, {"title": "x", "body": "y"}, KEY)
    unauthorized = Recorder({("POST", "/v1/pages"): httpx.Response(401, json={})})
    with unauthorized.client() as client:
        with pytest.raises(Denied, match="Reconnect Notion to allow actions"):
            tool("notion.create_page").run(
                client, "t", PAGE, {"parent_id": PAGE, "title": "x", "markdown": ""}, KEY
            )
    limited = Recorder(
        {
            ("POST", "/repos/owner/repo/issues"): httpx.Response(
                403, headers={"x-ratelimit-remaining": "0"}, json={}
            )
        }
    )
    with limited.client() as client:
        with pytest.raises(Denied, match="rate limit"):
            tool("github.create_issue").run(client, "t", REPO, {"title": "x", "body": "y"}, KEY)


def test_resource_and_key_come_from_the_grant_not_the_model():
    create = tool("github.create_issue")
    recorder = Recorder({})
    with recorder.client() as client:
        with pytest.raises(Denied):
            create.run(client, "t", "https://evil.example/x", {"title": "x", "body": "y"}, KEY)
        with pytest.raises(Denied):
            create.run(client, "t", REPO, {"title": "x", "body": "y"}, "k -->")
        with pytest.raises(Denied, match="marker"):
            create.run(client, "t", REPO, {"title": "x", "body": "<!-- aedrova:a:1 -->"}, KEY)
        with pytest.raises(Denied, match="marker"):
            tool("notion.append").run(
                client, "t", PAGE, {"page_id": PAGE, "markdown": "aedrova:a:1"}, KEY
            )
    assert recorder.seen == []


def test_write_schemas_bound_every_model_input():
    writes = [t for t in tools() if t.effect == "write" and t.provider in {"notion", "github"}]
    assert {t.name for t in writes} == {
        "notion.create_page",
        "notion.append",
        "notion.update_properties",
        "notion.create_row",
        "github.create_issue",
        "github.comment",
        "github.label",
        "github.close_issue",
        "github.open_pull_request",
        "github.comment_pull_request",
        "github.request_review",
        "github.merge_pull_request",
    }

    def bounded(schema, path):
        kind = schema.get("type")
        if kind == "string":
            assert "maxLength" in schema or "enum" in schema, path
        if kind == "integer":
            assert "maximum" in schema and "minimum" in schema, path
        if kind == "array":
            assert "maxItems" in schema, path
            bounded(schema["items"], path + "[]")
        if kind == "object":
            for name, item in schema.get("properties", {}).items():
                bounded(item, path + "." + name)
            if "additionalProperties" in schema:
                assert "maxProperties" in schema, path
                bounded(schema["additionalProperties"], path + ".*")

    for write in writes:
        bounded({"type": "object", **write.schema}, write.name)
        assert "resource" not in write.schema.get("properties", {})
    close = tool("github.close_issue")
    with pytest.raises(Denied):
        validate(close, {"issue": 0, "reason": "completed"})
    with pytest.raises(Denied):
        validate(tool("github.label"), {"issue": 1, "labels": ["x"] * 21})
    with pytest.raises(Denied):
        validate(tool("github.label"), {"issue": 1, "labels": [3]})
    with pytest.raises(Denied):
        validate(tool("notion.update_properties"), {"page_id": PAGE, "properties": {"A": 1}})


# ---------------------------------------------------------------- scopes


def test_every_write_tool_scope_has_a_connect_path():
    enabled = Config(
        github_bud_writes=True,
        notion_bud_writes=True,
        stripe_bud_writes=True,
        vercel_bud_writes=True,
        figma_bud_writes=True,
    )
    for write in (t for t in tools() if t.effect == "write"):
        grantable = write.scopes <= grantable_scopes(enabled, connection_provider(write.provider))
        # Tools waiting on provider review must stay out of reach of every connection.
        assert grantable is not write.review, write.name
    disabled = Config()
    for provider in ("github", "notion", "stripe", "vercel"):
        assert WRITE_SCOPE not in grantable_scopes(disabled, provider)


@pytest.mark.parametrize("enabled", [True, False])
def test_write_scope_is_stored_only_when_writes_are_enabled(oauth_system, enabled):  # noqa: F811
    oauth, dot, user, _ = oauth_system
    oauth.config.notion_bud_writes = enabled
    token = oauth.token("notion", code="authorization-code")
    assert (WRITE_SCOPE in token["scopes"]) is enabled
    refreshed = oauth.token("notion", refresh="oauth-refresh-private")
    assert (WRITE_SCOPE in refreshed["scopes"]) is enabled


# ---------------------------------------------------------------- review fixes


def test_notion_find_skips_rows_without_a_valid_id():
    create = tool("notion.create_page")
    recorder = Recorder(
        {
            ("POST", "/v1/search"): {
                "results": [title_page("not-a-uuid", "Broken"), title_page(NEW, "Launch")],
                "has_more": False,
            },
            ("GET", "/v1/blocks/" + NEW + "/children?page_size=100"): children(marker_block()),
        }
    )
    with recorder.client() as client:
        assert create.find(client, "t", PAGE, KEY)["id"] == NEW


def test_notion_heading_needs_hashes_then_a_space():
    from aedrova_site.bud_tools.notion import blocks

    kinds = [b["type"] for b in blocks("#tag\n# One\n###### Six\n####### Seven\n#")]
    assert kinds == ["paragraph", "heading_1", "heading_3", "paragraph", "paragraph"]


class FakeConnections:
    """Just enough of BudConnections for toolset(): rows, config and transport."""

    def __init__(self, provider, resource, scopes, config):
        self.dots = type("Dots", (), {"config": config})()
        self.transport = None
        self.row = {
            "id": "c1",
            "provider": provider,
            "resource": resource,
            "scopes": scopes,
            "expires": 2**40,
            "dot_version": 1,
            "status": "Connected",
        }

    def rows(self, dot, user, prune=True):
        return [self.row]


@pytest.mark.parametrize("provider,resource", [("github", REPO), ("notion", PAGE)])
def test_write_tools_follow_the_provider_write_flag(provider, resource):
    from aedrova_site.bud_tools.registry import actions, toolset

    dot = {"version": 1}
    flag = provider + "_bud_writes"
    writes = {t.name for t in tools() if t.provider == provider and t.effect == "write"}

    off = FakeConnections(provider, resource, "", Config())
    result = toolset(off, dot, "u")
    listed = {t.name for t, _ in result.available} | {b["name"] for b in result.blocked}
    assert not writes & listed
    assert actions(off.row, off.dots.config) == "none"

    on = FakeConnections(provider, resource, "", Config(**{flag: True}, bud_tasks_enabled=True))
    result = toolset(on, dot, "u")
    blocked = {b["name"]: b for b in result.blocked}
    assert writes <= set(blocked)
    name = "GitHub" if provider == "github" else "Notion"
    assert all(blocked[w]["fix"] == "Reconnect " + name + " to allow actions" for w in writes)
    assert actions(on.row, on.dots.config) == "reconnect"

    on.row["scopes"] = "aedrova:write"
    result = toolset(on, dot, "u")
    assert writes <= {t.name for t, _ in result.available}
    assert actions(on.row, on.dots.config) == "ready"


@pytest.mark.parametrize(
    "schema,good,bad",
    [
        ({"type": "integer", "minimum": 1, "maximum": 9}, 1, 0),
        ({"type": "array", "items": {"type": "string"}, "maxItems": 5}, ["a"], ["a", 2]),
        ({"type": "array", "items": {"type": "string"}, "maxItems": 2}, ["a", "b"], ["a"] * 3),
        (
            {"type": "object", "maxProperties": 5, "additionalProperties": {"type": "string"}},
            {"a": "x"},
            {"a": 1},
        ),
        (
            {
                "type": "object",
                "maxProperties": 5,
                "propertyNames": {"maxLength": 3},
                "additionalProperties": {"type": "string"},
            },
            {"abc": "x"},
            {"abcd": "x"},
        ),
        (
            {"type": "object", "maxProperties": 1, "additionalProperties": {"type": "string"}},
            {"a": "x"},
            {"a": "x", "b": "y"},
        ),
    ],
    ids=["minimum", "items", "maxItems", "additionalProperties", "propertyNames", "maxProperties"],
)
def test_validate_enforces_each_schema_rule(schema, good, bad):
    from aedrova_site.bud_tools.registry import Tool

    probe = Tool(
        name="github.probe",
        provider="github",
        title="Probe",
        description="",
        schema={"type": "object", "properties": {"v": schema}, "required": ["v"]},
        effect="read",
        risk="low",
        scopes=frozenset(),
        run=None,
        verify=None,
        find=None,
    )
    assert validate(probe, {"v": good}) == {"v": good}
    with pytest.raises(Denied):
        validate(probe, {"v": bad})


def test_write_with_an_unknown_outcome_is_uncertain_not_a_plain_failure():
    from aedrova_site.bud_tools.http import Uncertain, send

    url = "https://api.notion.com/v1/pages"

    def outcome(handler, method):
        with httpx.Client(transport=httpx.MockTransport(handler)) as client:
            with pytest.raises(Denied) as raised:
                send(
                    client, "Notion", method, url, headers={}, body={} if method != "GET" else None
                )
        return raised.value

    def server_error(request):
        return httpx.Response(502)

    def dropped(request):
        raise httpx.ReadTimeout("no answer", request=request)

    def refused(request):
        raise httpx.ConnectError("refused", request=request)

    for handler in (server_error, dropped):
        error = outcome(handler, "POST")
        assert isinstance(error, Uncertain) and "Retry" not in str(error)
        assert isinstance(outcome(handler, "PATCH"), Uncertain)
        assert not isinstance(outcome(handler, "GET"), Uncertain)
    # Never sent: an ordinary failure that is safe to report and retry.
    error = outcome(refused, "POST")
    assert not isinstance(error, Uncertain)
    assert str(error) == "Notion is temporarily unavailable. Retry shortly."
