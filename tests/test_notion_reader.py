"""Notion reads: pagination, nested blocks, sub-pages and the shared-pages overview."""

import json
from uuid import uuid4

import httpx
import pytest

from aedrova_site.bud_discovery import resources
from aedrova_site.bud_providers import CATALOG, ReadProvider
from aedrova_site.bud_tasks.loop import OUTPUT_LIMIT, _payload
from aedrova_site.store import Denied

PAGE = str(uuid4())
TOGGLE = str(uuid4())
CHILD = str(uuid4())


def rich(text):
    return [{"plain_text": text}]


def block(kind, text="", **extra):
    return {"id": str(uuid4()), "type": kind, kind: {"rich_text": rich(text)}, **extra}


def notion(requests):
    def handler(request):
        requests.append(request)
        url = str(request.url)
        if url.endswith("/v1/search"):
            body = json.loads(request.content)
            assert body["filter"] == {"property": "object", "value": "page"}
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "id": PAGE,
                            "last_edited_time": "2026-11-20T10:00:00Z",
                            "properties": {"t": {"type": "title", "title": rich("Roadmap")}},
                        },
                        {"id": str(uuid4()), "archived": True, "properties": {}},
                    ]
                },
            )
        if "/pages/" in url:
            return httpx.Response(
                200,
                json={
                    "id": PAGE,
                    "properties": {"Name": {"type": "title", "title": rich("Launch plan")}},
                },
            )
        if f"/blocks/{PAGE}/children" in url:
            if "start_cursor=next" in url:
                return httpx.Response(
                    200, json={"results": [block("paragraph", "Second page of blocks")]}
                )
            return httpx.Response(
                200,
                json={
                    "results": [
                        block("heading_1", "Goals"),
                        block(
                            "to_do",
                            "Ship the beta",
                            **{"to_do": {"checked": True, "rich_text": rich("Ship the beta")}},
                        ),
                        {**block("toggle", "Details"), "id": TOGGLE, "has_children": True},
                        {"id": CHILD, "type": "child_page", "child_page": {"title": "Pricing"}},
                    ],
                    "has_more": True,
                    "next_cursor": "next",
                },
            )
        if f"/blocks/{TOGGLE}/children" in url:
            return httpx.Response(200, json={"results": [block("paragraph", "Nested detail")]})
        if f"/blocks/{CHILD}/children" in url:
            return httpx.Response(200, json={"results": [block("paragraph", "Pro is $20")]})
        return httpx.Response(404, json={})

    return httpx.MockTransport(handler)


def test_page_read_follows_pagination_nesting_and_sub_pages():
    seen = []
    adapter = ReadProvider("notion", transport=notion(seen))
    result = adapter.execute("private-fixture-token", PAGE, "page")
    records = result["records"]
    assert records["title"] == ["Launch plan"]
    assert "# Goals" in records["text"] and "[x] Ship the beta" in records["text"]
    assert "Second page of blocks" in records["text"]
    assert "  Nested detail" in records["text"]  # indented under its toggle
    assert "[Page] Pricing" in records["text"]
    assert records["sub_pages"] == [{"title": "Pricing", "text": "Pro is $20"}]
    assert "sub-pages" in result["coverage"] and result["untrusted"]
    assert all(r.method == "GET" and r.url.scheme == "https" for r in seen)
    assert "private-fixture-token" not in json.dumps(result)
    adapter.close()


def test_request_budget_caps_a_runaway_page():
    seen = []

    def endless(request):
        seen.append(request)
        if "/pages/" in str(request.url):
            return httpx.Response(200, json={"id": PAGE, "properties": {}})
        return httpx.Response(
            200,
            json={
                "results": [block("paragraph", "x")],
                "has_more": True,
                "next_cursor": f"cursor-{len(seen)}",
            },
        )

    adapter = ReadProvider("notion", transport=httpx.MockTransport(endless))
    records = adapter.execute("private-fixture-token", PAGE, "page")["records"]
    assert len(seen) == 19  # the page itself, then 18 block requests
    assert records["truncated"] is True
    assert "18 requests" in " ".join(records["left_out"])
    adapter.close()


def test_shared_pages_overview_lists_titles_only_and_skips_archived():
    seen = []
    adapter = ReadProvider("notion", transport=notion(seen))
    result = adapter.execute("private-fixture-token", PAGE, "workspace")
    assert [p["title"] for p in result["records"]["pages"]] == ["Roadmap"]
    assert result["coverage"].startswith("The 25 most recently edited")
    assert [r.method for r in seen] == ["POST"]  # a read-only search, nothing written
    adapter.close()


def test_notion_offers_two_read_only_tools():
    assert set(CATALOG["notion"][4]) == {"page", "workspace"}


def test_credentials_in_page_text_are_withheld():
    secret = "ntn_" + "A" * 30

    def leaky(request):
        if "/pages/" in str(request.url):
            return httpx.Response(200, json={"id": PAGE, "properties": {}})
        return httpx.Response(200, json={"results": [block("paragraph", secret)]})

    adapter = ReadProvider("notion", transport=httpx.MockTransport(leaky))
    try:
        adapter.execute("private-fixture-token", PAGE, "page")
        raised = False
    except Exception as error:
        raised = "withheld" in str(error)
    assert raised
    adapter.close()


def child(title, identifier=None):
    return {
        "id": identifier or str(uuid4()),
        "type": "child_page",
        "child_page": {"title": title},
    }


def read(blocks, tool="page"):
    """Read PAGE, answering each block request with ``blocks(id, url)`` (a list or a response)."""
    seen = []

    def handler(request):
        url = str(request.url)
        if "/pages/" in url:
            return httpx.Response(200, json={"id": PAGE, "properties": {}})
        seen.append(url)
        reply = blocks(url.split("/blocks/")[-1].split("/")[0], url)
        return httpx.Response(200, json={"results": reply}) if isinstance(reply, list) else reply

    adapter = ReadProvider("notion", transport=httpx.MockTransport(handler))
    try:
        return adapter.execute("private-fixture-token", PAGE, tool)["records"], seen
    finally:
        adapter.close()


def test_a_complete_read_is_not_marked_truncated():
    exact = [block("paragraph", "x") for _ in range(300)]
    records, _ = read(lambda i, url: exact)
    assert records["truncated"] is False and records["left_out"] == []


def test_a_page_over_the_block_limit_is_marked_truncated():
    records, _ = read(lambda i, url: [block("paragraph", "x") for _ in range(301)])
    assert records["truncated"] is True and "300 blocks" in " ".join(records["left_out"])
    assert len(records["text"].splitlines()) == 300


@pytest.mark.parametrize(
    "content,limit",
    [
        ([("x", 81)], "80 blocks"),
        ([("y" * 2000, 3)], "5,000 characters"),
    ],
)
def test_a_sub_page_over_its_own_limits_is_named(content, limit):
    def blocks(identifier, url):
        if identifier == PAGE:
            return [child("Pricing", CHILD)]
        return [block("paragraph", text) for text, count in content for _ in range(count)]

    records, _ = read(blocks)
    note = " ".join(records["left_out"])
    assert records["truncated"] is True and "Pricing" in note and limit in note


def test_unread_sub_pages_are_counted_past_the_first_five():
    records, _ = read(
        lambda i, url: [child(f"S{n}") for n in range(7)] if i == PAGE else [block("quote", "q")]
    )
    assert len(records["sub_pages"]) == 5 and records["truncated"] is True
    assert "2 sub-pages were not read" in " ".join(records["left_out"])


def test_unread_sub_pages_are_counted_when_requests_are_spent():
    def blocks(identifier, url):
        if identifier != PAGE:
            return [block("paragraph", "n")]
        nested = [{**block("toggle", "t"), "has_children": True} for _ in range(14)]
        return nested + [child(f"S{n}") for n in range(5)]

    records, seen = read(blocks)
    assert len(records["sub_pages"]) == 1 and len(seen) <= 18
    assert "4 sub-pages were not read" in " ".join(records["left_out"])


def test_a_sub_page_inside_a_toggle_is_read():
    def blocks(identifier, url):
        if identifier == PAGE:
            return [{**block("toggle", "More"), "id": TOGGLE, "has_children": True}]
        return [child("Pricing", CHILD)] if identifier == TOGGLE else [block("quote", "Pro")]

    records, _ = read(blocks)
    assert records["sub_pages"] == [{"title": "Pricing", "text": "> Pro"}]


def test_pages_inside_a_sub_page_are_reported_as_not_read():
    records, _ = read(lambda i, url: [child("Pricing", CHILD)] if i == PAGE else [child("Deep")])
    note = " ".join(records["left_out"])
    assert records["truncated"] is True and "Pricing" in note and "1 page inside it" in note


def test_nesting_past_three_levels_is_marked_truncated():
    records, seen = read(lambda i, url: [{**block("toggle", "d"), "has_children": True}])
    assert len(seen) == 4 and records["truncated"] is True
    assert "three levels" in " ".join(records["left_out"])


def test_left_out_survives_the_bud_loop_cutting_a_long_page_short():
    records, _ = read(lambda i, url: [block("paragraph", "word " * 1000) for _ in range(5)])
    sent = _payload({"records": records})
    assert len(records["text"]) == 20000 and sent.endswith("(cut short)")
    assert "20,000 characters" in sent[:OUTPUT_LIMIT] and '"truncated": true' in sent


def timeout():
    raise httpx.ReadTimeout("slow")


@pytest.mark.parametrize(
    "failure",
    [
        lambda: httpx.Response(403, json={}),
        lambda: httpx.Response(404, json={}),
        lambda: httpx.Response(429, json={}),
        lambda: httpx.Response(200, json={}),
        lambda: [{**block("paragraph"), "paragraph": {"rich_text": None}}],
        timeout,
    ],
    ids=["403", "404", "429", "no-results", "malformed-block", "timeout"],
)
def test_a_failing_sub_page_keeps_the_main_page(failure):
    records, _ = read(
        lambda i, url: [block("quote", "Main"), child("Pricing", CHILD)] if i == PAGE else failure()
    )
    note = " ".join(records["left_out"])
    assert "> Main" in records["text"] and records["sub_pages"] == []
    assert records["truncated"] is True and "Pricing" in note and "could not be read" in note


def test_an_inaccessible_sub_page_does_not_stop_the_next_one():
    def blocks(identifier, url):
        if identifier == PAGE:
            return [child("Private", CHILD), child("Open")]
        if identifier == CHILD:
            return httpx.Response(404, json={})
        return [block("quote", "ok")]

    records, _ = read(blocks)
    assert records["sub_pages"] == [{"title": "Open", "text": "> ok"}]


def test_a_rate_limit_stops_further_sub_page_requests():
    records, seen = read(
        lambda i, url: (
            [child(f"S{n}") for n in range(3)] if i == PAGE else httpx.Response(429, json={})
        )
    )
    assert len(seen) == 2  # the main page and the one refused sub-page
    assert "2 sub-pages were not read" in " ".join(records["left_out"])


def test_an_expired_sign_in_on_a_sub_page_is_still_an_error():
    with pytest.raises(Denied, match="Needs authorization"):
        read(lambda i, url: [child("S")] if i == PAGE else httpx.Response(401, json={}))


@pytest.mark.parametrize(
    "status,message",
    [
        (401, "Needs authorization"),
        (403, "Permission issue"),
        (404, "Permission issue"),
        (429, "rate limit"),
        (500, "temporarily unavailable"),
    ],
)
def test_a_failing_main_page_is_a_clear_error(status, message):
    with pytest.raises(Denied, match=message):
        read(lambda i, url: httpx.Response(status, json={}))


@pytest.mark.parametrize("body", [{}, {"results": None}, {"results": {}}, {"results": ["x"]}])
@pytest.mark.parametrize("tool", ["page", "workspace"])
def test_a_missing_or_malformed_list_is_an_error(tool, body):
    with pytest.raises(Denied, match="incomplete response"):
        read(lambda i, url: httpx.Response(200, json=body), tool)


@pytest.mark.parametrize(
    "body",
    [
        {"results": [], "has_more": True},
        {"results": [{**block("toggle", "t"), "id": None, "has_children": True}]},
    ],
    ids=["no-cursor", "no-block-id"],
)
def test_content_notion_did_not_locate_is_marked_incomplete(body):
    records, _ = read(lambda i, url: httpx.Response(200, json=body))
    assert records["truncated"] is True and "incomplete" in " ".join(records["left_out"])


def test_a_repeated_cursor_stops_without_duplicating_text():
    same = block("paragraph", "once")
    records, seen = read(
        lambda i, url: httpx.Response(
            200, json={"results": [same], "has_more": True, "next_cursor": "again"}
        )
    )
    assert len(seen) == 2 and records["text"] == "once"
    assert records["truncated"] is True and "repeated" in " ".join(records["left_out"])


# Built at run time so no literal in this file looks like a credential.
SECRETS = {
    "aws": "AKIA" + "B" * 16,
    "google": "GOCSPX-" + "a" * 28,
    "stripe-webhook": "whsec_" + "a" * 32,
    "github-fine-grained": "github_pat_" + "a" * 50,
}


@pytest.mark.parametrize("secret", SECRETS.values(), ids=SECRETS)
@pytest.mark.parametrize("place", ["text", "nested", "sub-page", "sub-page title", "failed title"])
def test_every_known_credential_is_withheld_from_a_page(place, secret):
    def blocks(identifier, url):
        if identifier == PAGE:
            return {
                "text": [block("paragraph", secret)],
                "nested": [{**block("toggle", "t"), "id": TOGGLE, "has_children": True}],
                "sub-page": [child("S", CHILD)],
                "sub-page title": [child(secret, CHILD)],
                "failed title": [child(secret, CHILD)],
            }[place]
        if place == "failed title":
            return httpx.Response(404, json={})
        return [block("paragraph", "clean" if place == "sub-page title" else secret)]

    with pytest.raises(Denied, match="withheld") as caught:
        read(blocks)
    assert secret not in str(caught.value)


def titled(secret):
    page = {"id": PAGE, "properties": {"t": {"type": "title", "title": rich(secret)}}}
    return httpx.MockTransport(lambda request: httpx.Response(200, json={"results": [page]}))


@pytest.mark.parametrize("secret", SECRETS.values(), ids=SECRETS)
def test_a_credential_in_a_shared_page_title_is_withheld(secret):
    adapter = ReadProvider("notion", transport=titled(secret))
    with pytest.raises(Denied, match="withheld"):
        adapter.execute("private-fixture-token", PAGE, "workspace")
    adapter.close()


@pytest.mark.parametrize("secret", SECRETS.values(), ids=SECRETS)
def test_the_page_picker_offers_the_page_without_a_credential_in_its_title(secret):
    choices = resources("notion", "private-fixture-token", titled("Keys " + secret))
    assert choices == [{"id": PAGE, "name": "Name withheld"}]
