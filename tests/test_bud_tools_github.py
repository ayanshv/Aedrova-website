"""GitHub pull request tools: exact requests, markers, idempotent reviews and safe merges."""

import httpx
import pytest
from test_bud_write_tools import GH_MARKER, KEY, REPO, Recorder, body, tool

from aedrova_site.bud_tools import validate
from aedrova_site.bud_tools.http import Uncertain, VendorError
from aedrova_site.bud_tools.registry import WRITE_FLAGS, offered
from aedrova_site.config import Config
from aedrova_site.store import Denied

PULLS = "/repos/owner/repo/pulls"
NEWEST = PULLS + "?state=all&sort=created&direction=desc&per_page=50"
SHA = "a" * 40


def pull(number=12, state="open", merged=False, body_text="Adds a thing", **extra):
    return {
        "number": number,
        "html_url": "https://github.com/owner/repo/pull/" + str(number),
        "title": "Add a thing",
        "state": state,
        "merged": merged,
        "merged_at": "2026-12-10T10:00:00Z" if merged else None,
        "merge_commit_sha": "b" * 40 if merged else None,
        "draft": False,
        "user": {"login": "octo"},
        "base": {"ref": "main", "sha": "c" * 40},
        "head": {"ref": "feature", "sha": SHA},
        "mergeable": True,
        "mergeable_state": "clean",
        "body": body_text,
        "updated_at": "2026-12-10T09:00:00Z",
        **extra,
    }


def test_new_pull_request_tools_are_registered_with_the_right_effect_and_risk():
    expected = {
        "github.list_pull_requests": ("read", "low"),
        "github.read_pull_request": ("read", "low"),
        "github.open_pull_request": ("write", "low"),
        "github.comment_pull_request": ("write", "low"),
        "github.request_review": ("write", "low"),
        "github.merge_pull_request": ("write", "consequential"),
    }
    for name, (effect, risk) in expected.items():
        found = tool(name)
        assert (found.effect, found.risk) == (effect, risk), name
        if effect == "write":
            assert found.scopes == frozenset({"aedrova:write"})
            assert found.find is not None and found.verify is not None
            # Behind the existing GitHub write flag, default off.
            assert WRITE_FLAGS["github"] == "github_bud_writes"
            assert not offered(found, Config())
            assert offered(found, Config(github_bud_writes=True))
        else:
            assert offered(found, Config())


# ---------------------------------------------------------------- reads


def test_list_pull_requests_returns_at_most_30_by_state():
    listing = tool("github.list_pull_requests")
    assert listing.schema["properties"]["state"]["enum"] == ["open", "closed", "all"]
    recorder = Recorder(
        {
            ("GET", PULLS + "?state=closed&sort=updated&direction=desc&per_page=30"): [
                pull(state="closed", merged=True),
                pull(number=11, state="closed"),
            ]
        }
    )
    with recorder.client() as client:
        result = listing.run(client, "t", REPO, validate(listing, {"state": "closed"}), KEY)
    assert result["pull_requests"][0] == {
        "number": 12,
        "title": "Add a thing",
        "state": "closed",
        "merged": True,
        "draft": False,
        "author": "octo",
        "base": "main",
        "head": "feature",
        "head_sha": SHA,
        "url": "https://github.com/owner/repo/pull/12",
        "updated": "2026-12-10T09:00:00Z",
    }
    assert result["pull_requests"][1]["merged"] is False
    with pytest.raises(Denied):
        validate(listing, {"state": "merged"})


def test_list_pull_requests_defaults_to_open():
    listing = tool("github.list_pull_requests")
    recorder = Recorder(
        {("GET", PULLS + "?state=open&sort=updated&direction=desc&per_page=30"): []}
    )
    with recorder.client() as client:
        assert listing.run(client, "t", REPO, {}, KEY) == {"pull_requests": []}


def test_read_pull_request_summarises_checks_files_and_caps_the_body():
    read = tool("github.read_pull_request")
    files = [
        {"filename": "f" + str(i) + ".py", "additions": i, "deletions": 1, "patch": "x"}
        for i in range(100)
    ]
    recorder = Recorder(
        {
            ("GET", PULLS + "/12"): pull(body_text="b" * 5000),
            ("GET", PULLS + "/12/files?per_page=100"): files,
            ("GET", "/repos/owner/repo/commits/" + SHA + "/check-runs?per_page=100"): {
                "total_count": 3,
                "check_runs": [
                    {"status": "completed", "conclusion": "success"},
                    {"status": "completed", "conclusion": "failure"},
                    {"status": "in_progress", "conclusion": None},
                ],
            },
        }
    )
    with recorder.client() as client:
        result = read.run(client, "t", REPO, validate(read, {"number": 12}), KEY)
    assert result["number"] == 12 and result["title"] == "Add a thing"
    assert result["state"] == "open" and result["merged"] is False
    assert result["author"] == "octo"
    assert (result["base"], result["head"]) == ("main", "feature")
    assert result["head_sha"] == SHA
    assert result["mergeable_state"] == "clean"
    assert result["checks"] == {"total": 3, "passed": 1, "failed": 1, "pending": 1}
    assert len(result["files"]) == 100
    assert result["files"][3] == {"name": "f3.py", "additions": 3, "deletions": 1}
    assert len(result["body"]) == 4000
    assert result["url"] == "https://github.com/owner/repo/pull/12"


def test_read_pull_request_without_checks_access_still_reads():
    read = tool("github.read_pull_request")
    recorder = Recorder(
        {
            ("GET", PULLS + "/12"): pull(),
            ("GET", PULLS + "/12/files?per_page=100"): [],
            (
                "GET",
                "/repos/owner/repo/commits/" + SHA + "/check-runs?per_page=100",
            ): httpx.Response(403, json={"message": "Resource not accessible by integration"}),
        }
    )
    with recorder.client() as client:
        result = read.run(client, "t", REPO, {"number": 12}, KEY)
    assert result["checks"] == "Not available"


def test_read_pull_request_missing_says_pull_request():
    read = tool("github.read_pull_request")
    recorder = Recorder({("GET", PULLS + "/99"): httpx.Response(404, json={})})
    with recorder.client() as client, pytest.raises(Denied, match="pull request"):
        read.run(client, "t", REPO, {"number": 99}, KEY)


# ---------------------------------------------------------------- open


def test_open_pull_request_sends_marker_verifies_and_finds():
    open_ = tool("github.open_pull_request")
    made = pull(body_text="Adds a thing\n\n" + GH_MARKER)
    recorder = Recorder(
        {
            ("POST", PULLS): httpx.Response(201, json=made),
            ("GET", PULLS + "/12"): made,
            ("GET", NEWEST): [pull(number=13, body_text="other"), made],
        }
    )
    clean = validate(
        open_,
        {
            "title": "Add a thing",
            "head": "feature",
            "base": "main",
            "body": "Adds a thing",
            "draft": True,
        },
    )
    with recorder.client() as client:
        result = open_.run(client, "t", REPO, clean, KEY)
        assert open_.verify(client, "t", REPO, result) is True
        assert open_.find(client, "t", REPO, KEY, clean) == result
        assert open_.find(client, "t", REPO, "task-2:1", clean) is None
    assert body(recorder.seen[0]) == {
        "title": "Add a thing",
        "head": "feature",
        "base": "main",
        "body": "Adds a thing\n\n" + GH_MARKER,
        "draft": True,
    }
    assert result == {
        "number": 12,
        "url": "https://github.com/owner/repo/pull/12",
        "title": "Add a thing",
        "key": KEY,
    }
    edited = Recorder({("GET", PULLS + "/12"): pull(body_text="Adds a thing")})
    with edited.client() as client:
        assert open_.verify(client, "t", REPO, result) is False


def test_open_pull_request_bounds_and_refuses_forged_markers():
    open_ = tool("github.open_pull_request")
    props = open_.schema["properties"]
    assert props["title"]["maxLength"] == 256
    assert props["head"]["maxLength"] == 255 and props["base"]["maxLength"] == 255
    assert props["body"]["maxLength"] == 20000
    assert props["draft"]["type"] == "boolean"
    recorder = Recorder({})
    with recorder.client() as client, pytest.raises(Denied, match="marker"):
        open_.run(
            client,
            "t",
            REPO,
            {"title": "x", "head": "a", "base": "main", "body": "<!-- aedrova:a:1 -->"},
            KEY,
        )
    assert recorder.seen == []


# ---------------------------------------------------------------- comment


def test_comment_pull_request_reuses_the_issue_comment_path():
    comment = tool("github.comment_pull_request")
    made = {
        "id": 55,
        "html_url": "https://github.com/owner/repo/pull/12#issuecomment-55",
        "issue_url": "https://api.github.com/repos/owner/repo/issues/12",
        "body": "Looks good\n\n" + GH_MARKER,
    }
    recorder = Recorder(
        {
            ("GET", PULLS + "/12"): pull(),
            ("POST", "/repos/owner/repo/issues/12/comments"): httpx.Response(201, json=made),
            ("GET", "/repos/owner/repo/issues/comments/55"): made,
            (
                "GET",
                "/repos/owner/repo/issues/comments?sort=created&direction=desc&per_page=50",
            ): [made],
        }
    )
    clean = validate(comment, {"number": 12, "body": "Looks good"})
    with recorder.client() as client:
        result = comment.run(client, "t", REPO, clean, KEY)
        assert comment.verify(client, "t", REPO, result) is True
        assert comment.find(client, "t", REPO, KEY, clean) == result
    assert body(recorder.seen[1]) == {"body": "Looks good\n\n" + GH_MARKER}
    assert result == {"id": 55, "issue": 12, "url": made["html_url"], "key": KEY}


def test_comment_pull_request_refuses_a_plain_issue():
    comment = tool("github.comment_pull_request")
    recorder = Recorder({("GET", PULLS + "/7"): httpx.Response(404, json={})})
    with recorder.client() as client, pytest.raises(Denied, match="pull request"):
        comment.run(client, "t", REPO, {"number": 7, "body": "hi"}, KEY)
    assert [r.method for r in recorder.seen] == ["GET"]


# ---------------------------------------------------------------- request_review


def reviewers(*logins):
    return {"users": [{"login": name} for name in logins], "teams": []}


def test_request_review_posts_only_missing_reviewers_and_verifies():
    review = tool("github.request_review")
    assert review.schema["properties"]["reviewers"]["maxItems"] == 10
    route = PULLS + "/12/requested_reviewers"
    state = {"requested": ["ana"]}

    def handler(request):
        path = request.url.raw_path.decode()
        assert path == route
        if request.method == "POST":
            state["requested"] += body(request)["reviewers"]
            return httpx.Response(201, json=pull())
        return httpx.Response(200, json=reviewers(*state["requested"]))

    seen = []

    def recording(request):
        seen.append(request)
        return handler(request)

    clean = validate(review, {"number": 12, "reviewers": ["ana", "ben"]})
    with httpx.Client(transport=httpx.MockTransport(recording)) as client:
        result = review.run(client, "t", REPO, clean, KEY)
        assert review.verify(client, "t", REPO, result) is True
        assert review.find(client, "t", REPO, KEY, clean) == result
        assert review.find(client, "t", REPO, KEY, {**clean, "reviewers": ["cat"]}) is None
    post = next(r for r in seen if r.method == "POST")
    assert body(post) == {"reviewers": ["ben"]}
    assert result == {"number": 12, "reviewers": ["ana", "ben"]}


def test_request_review_already_requested_is_a_success_without_a_post():
    review = tool("github.request_review")
    recorder = Recorder({("GET", PULLS + "/12/requested_reviewers"): reviewers("ana", "ben")})
    with recorder.client() as client:
        result = review.run(client, "t", REPO, {"number": 12, "reviewers": ["Ana"]}, KEY)
    assert result == {"number": 12, "reviewers": ["Ana"]}
    assert all(r.method == "GET" for r in recorder.seen)


# ---------------------------------------------------------------- merge


def test_merge_pull_request_is_consequential_and_passes_the_head_sha():
    merge = tool("github.merge_pull_request")
    assert merge.risk == "consequential"
    assert merge.schema["properties"]["method"]["enum"] == ["merge", "squash", "rebase"]
    recorder = Recorder(
        {
            ("GET", PULLS + "/12"): pull(),
            ("PUT", PULLS + "/12/merge"): {"sha": "b" * 40, "merged": True, "message": "ok"},
        }
    )
    clean = validate(merge, {"number": 12, "method": "squash", "sha": SHA})
    with recorder.client() as client:
        result = merge.run(client, "t", REPO, clean, KEY)
    put = recorder.seen[1]
    assert body(put) == {"merge_method": "squash", "sha": SHA}
    assert result == {
        "number": 12,
        "merged": True,
        "sha": "b" * 40,
        "url": "https://github.com/owner/repo/pull/12",
    }
    merged = Recorder({("GET", PULLS + "/12"): pull(state="closed", merged=True)})
    with merged.client() as client:
        assert merge.verify(client, "t", REPO, result) is True
    still_open = Recorder({("GET", PULLS + "/12"): pull()})
    with still_open.client() as client:
        assert merge.verify(client, "t", REPO, result) is False


def test_merge_already_merged_returns_the_result_without_merging_again():
    merge = tool("github.merge_pull_request")
    recorder = Recorder({("GET", PULLS + "/12"): pull(state="closed", merged=True)})
    clean = {"number": 12, "method": "merge", "sha": SHA}
    expected = {
        "number": 12,
        "merged": True,
        "sha": "b" * 40,
        "url": "https://github.com/owner/repo/pull/12",
    }
    with recorder.client() as client:
        assert merge.run(client, "t", REPO, clean, KEY) == expected
        assert merge.find(client, "t", REPO, KEY, clean) == expected
    assert all(r.method == "GET" for r in recorder.seen)
    unmerged = Recorder({("GET", PULLS + "/12"): pull()})
    with unmerged.client() as client:
        assert merge.find(client, "t", REPO, KEY, clean) is None


def test_merge_closed_without_merging_is_refused():
    merge = tool("github.merge_pull_request")
    recorder = Recorder({("GET", PULLS + "/12"): pull(state="closed")})
    with recorder.client() as client:
        with pytest.raises(Denied) as raised:
            merge.run(client, "t", REPO, {"number": 12, "method": "merge", "sha": SHA}, KEY)
        assert (
            merge.find(client, "t", REPO, KEY, {"number": 12, "method": "merge", "sha": SHA})
            is None
        )
    assert str(raised.value) == "This pull request is closed without merging."
    assert all(r.method == "GET" for r in recorder.seen)


@pytest.mark.parametrize("status", [405, 409])
def test_merge_refusal_names_githubs_reason(status):
    merge = tool("github.merge_pull_request")
    message = "Head branch was modified. Review and try the merge again."
    recorder = Recorder(
        {
            ("GET", PULLS + "/12"): pull(),
            ("PUT", PULLS + "/12/merge"): httpx.Response(status, json={"message": message}),
        }
    )
    with recorder.client() as client, pytest.raises(Denied) as raised:
        merge.run(client, "t", REPO, {"number": 12, "method": "merge", "sha": SHA}, KEY)
    # GitHub's reason is vendor text: kept as untrusted detail, never as Aedrova's message.
    assert str(raised.value) == "GitHub cannot merge this pull request."
    assert raised.value.detail == message
    assert isinstance(raised.value, VendorError)
    assert not isinstance(raised.value, Uncertain)  # a clear refusal, not an unknown outcome


def test_merge_refusal_reason_is_trimmed_to_200_characters():
    merge = tool("github.merge_pull_request")
    recorder = Recorder(
        {
            ("GET", PULLS + "/12"): pull(),
            ("PUT", PULLS + "/12/merge"): httpx.Response(405, json={"message": "x" * 500}),
        }
    )
    with recorder.client() as client, pytest.raises(Denied) as raised:
        merge.run(client, "t", REPO, {"number": 12, "method": "merge", "sha": SHA}, KEY)
    assert raised.value.detail == "x" * 200


def test_pull_request_write_schemas_are_bounded():
    for name in (
        "github.open_pull_request",
        "github.comment_pull_request",
        "github.request_review",
        "github.merge_pull_request",
    ):
        number = tool(name).schema["properties"].get("number")
        if number:
            assert number["minimum"] == 1 and number["maximum"] == 10**9
    with pytest.raises(Denied):
        validate(tool("github.request_review"), {"number": 1, "reviewers": ["a"] * 11})
    with pytest.raises(Denied):
        validate(tool("github.merge_pull_request"), {"number": 1, "method": "fast", "sha": SHA})
    with pytest.raises(Denied):
        validate(tool("github.read_pull_request"), {"number": 0})


def test_merge_needs_a_well_formed_sha_before_any_request():
    merge = tool("github.merge_pull_request")
    assert "sha" in merge.schema["required"]
    assert merge.schema["properties"]["sha"]["maxLength"] == 40
    assert "head_sha" in merge.description
    recorder = Recorder({})
    with recorder.client() as client:
        for bad in ("A" * 40, "a" * 39, "g" * 40, None):
            clean = {"number": 12, "method": "merge"}
            if bad is not None:
                clean["sha"] = bad
            with pytest.raises(Denied) as raised:
                merge.run(client, "t", REPO, clean, KEY)
            assert str(raised.value) == (
                "Read the pull request first, then merge the commit you read."
            )
    assert recorder.seen == []


def test_merge_refuses_a_pull_request_that_changed_since_it_was_read():
    merge = tool("github.merge_pull_request")
    recorder = Recorder({("GET", PULLS + "/12"): pull(head={"ref": "feature", "sha": "d" * 40})})
    with recorder.client() as client, pytest.raises(Denied) as raised:
        merge.run(client, "t", REPO, {"number": 12, "method": "merge", "sha": SHA}, KEY)
    assert str(raised.value) == (
        "This pull request changed since it was read. Read it again before merging."
    )
    assert [r.method for r in recorder.seen] == ["GET"]


def test_merge_answer_without_merged_true_is_uncertain():
    merge = tool("github.merge_pull_request")
    recorder = Recorder(
        {
            ("GET", PULLS + "/12"): pull(),
            ("PUT", PULLS + "/12/merge"): {"sha": "b" * 40, "message": "queued"},
        }
    )
    with recorder.client() as client, pytest.raises(Uncertain):
        merge.run(client, "t", REPO, {"number": 12, "method": "merge", "sha": SHA}, KEY)
