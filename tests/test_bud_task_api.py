"""Bud task, approval and activity API over SQLite with a fake identity and authority."""

import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_bud_authority import FakeFunctions

from aedrova_site.app import create_app
from aedrova_site.bud_tasks.authority import Authority
from aedrova_site.config import Config
from aedrova_site.store import Denied

HIDDEN = (
    "conversation",
    "lease_owner",
    "lease_until",
    "billing_workspace",
    "retry_after",
    "attempts",
)


class Env:
    pass


@pytest.fixture
def env(tmp_path):
    app = create_app(Config(database=f"sqlite:///{tmp_path / 'tasks.db'}"))
    app.state.config.bud_tasks_enabled = True
    e = Env()
    e.app, e.workspace, e.dot = app, str(uuid4()), str(uuid4())
    e.owner, e.member, e.admin, e.outsider = (str(uuid4()) for _ in range(4))
    e.functions = FakeFunctions()
    for user, role in ((e.owner, "member"), (e.member, "member"), (e.admin, "admin")):
        e.functions.roles[(e.workspace, user)] = role
    e.functions.buds[e.dot] = {"id": e.dot, "workspace_id": e.workspace, "name": "Builder"}
    app.state.bud_tasks.authority = Authority(app.state.store, functions=e.functions)
    identity = app.state.identity
    e.channel_calls = []

    def user(token):
        return {"id": token}

    def require(token, workspace, **_kwargs):
        if (workspace, token) not in e.functions.roles:
            raise Denied("You no longer have access to this workspace.")
        return {"id": token}

    def billing_context(token, workspace):
        require(token, workspace)
        return {"workspace": workspace, "billing_workspace": "bill-" + workspace, "user_id": token}

    def request(path, token, **_kwargs):
        e.channel_calls.append(path)
        return [{"id": "c-readable"}] if path.startswith("/rest/v1/channels?") else []

    identity.user, identity.require = user, require
    identity.billing_context, identity.request = billing_context, request
    e.tasks = app.state.bud_tasks.tasks
    e.activity = app.state.bud_tasks.activity
    with TestClient(app) as client:
        e.client = client
        yield e
    app.state.store.engine.dispose()


def call(e, method, path, user, **kwargs):
    return e.client.request(method, path, headers={"authorization": "Bearer " + user}, **kwargs)


def assign(e, user=None, **extra):
    body = {
        "workspace": e.workspace,
        "dot": e.dot,
        "request": "Summarize the open pull requests",
        "question": str(uuid4()),
        **extra,
    }
    return call(e, "POST", "/api/buds/tasks", user or e.owner, json=body)


def test_create_and_read_own_task(env):
    e = env
    created = assign(e, title="PR summary")
    assert created.status_code == 200, created.text
    task = created.json()["task"]
    assert task["state"] == "assigned" and task["title"] == "PR summary"
    assert task["assigned_by"] == e.owner and task["dot"] == e.dot
    assert not set(HIDDEN) & set(task)
    stored = e.tasks.get(task["id"])
    assert stored["billing_workspace"] == "bill-" + e.workspace
    assert stored["origin"] == "chat" and stored["reply_to"]
    rows = e.activity.recent(e.workspace, e.owner)
    assert [(r["kind"], r["task"], r["visible_to"]) for r in rows] == [
        ("task_assigned", task["id"], "user:" + e.owner)
    ]
    assert e.activity.recent(e.workspace, e.member) == []

    e.tasks.lease("worker")
    step = e.tasks.start_step(task["id"], "github.pulls", {"repo": "a/b", "note": "private"})
    e.tasks.finish_step(
        step["id"],
        "done",
        external_ref="https://github.com/a/b/pull/1",
        summary="Read 3 pull requests",
    )
    listing = call(e, "GET", "/api/buds/tasks", e.owner, params={"workspace": e.workspace})
    assert [t["id"] for t in listing.json()["items"]] == [task["id"]]
    other_dot = call(
        e,
        "GET",
        "/api/buds/tasks",
        e.owner,
        params={"workspace": e.workspace, "dot": str(uuid4())},
    )
    assert other_dot.json()["items"] == []
    detail = call(e, "GET", f"/api/buds/tasks/{task['id']}", e.owner).json()
    assert detail["task"]["id"] == task["id"] and detail["approval"] is None
    assert detail["steps"] == [
        {
            "seq": 1,
            "tool": "github.pulls",
            "state": "done",
            "summary": "Read 3 pull requests",
            "external_ref": "https://github.com/a/b/pull/1",
            "card": None,
        }
    ]
    assert "private" not in json.dumps(detail) and not set(HIDDEN) & set(detail["task"])

    untitled = assign(e, request="Check the deploy\nthen report back").json()["task"]
    assert untitled["title"] == "Check the deploy"
    cancelled = call(e, "POST", f"/api/buds/tasks/{untitled['id']}/cancel", e.owner)
    assert cancelled.status_code == 200 and cancelled.json()["task"]["state"] == "cancelled"
    again = call(e, "POST", f"/api/buds/tasks/{untitled['id']}/cancel", e.owner)
    assert again.status_code == 409 and again.json()["error"]


def test_one_task_per_question_until_it_ends_without_an_answer(env):
    e = env
    question = str(uuid4())
    first = assign(e, question=question)
    assert first.status_code == 200
    task = first.json()["task"]
    assert task["reply_to"] == question
    again = assign(e, question=question, request="Summarize the open pull requests again")
    assert again.status_code == 200 and again.json()["task"]["id"] == task["id"]
    assert [t["id"] for t in e.tasks.listing(e.workspace, e.owner)] == [task["id"]]
    assigned = [r for r in e.activity.recent(e.workspace, e.owner) if r["kind"] == "task_assigned"]
    assert len(assigned) == 1
    # Another person asking about the same message id, or another question, gets its own task.
    other = assign(e, question=str(uuid4())).json()["task"]
    assert other["id"] != task["id"]

    # A task waiting for approval is still the one for this question.
    worker = "w1"
    while (leased := e.tasks.lease(worker)) and leased["id"] != task["id"]:
        worker += "+"
    e.tasks.transition(task["id"], "running", worker_id=worker)
    e.tasks.request_approval(task["id"], 1, "Open a pull request", worker_id=worker)
    assert assign(e, question=question).json()["task"]["id"] == task["id"]

    # Failed, cancelled or blocked: the question may be asked again as a new task.
    for end in ("cancelled", "failed", "blocked"):
        current = assign(e, question=question).json()["task"]
        if end == "cancelled":
            assert current["id"] == task["id"]
            e.tasks.cancel(current["id"], e.owner)
        else:
            assert current["state"] == "assigned"
            e.tasks.transition(current["id"], end, error="Stopped")
        fresh = assign(e, question=question).json()["task"]
        assert fresh["id"] != current["id"] and fresh["state"] == "assigned"
        e.tasks.cancel(fresh["id"], e.owner)

    # A completed task already answered the question: it is returned, never repeated.
    done = assign(e, question=question).json()["task"]
    e.tasks.transition(done["id"], "planning")
    e.tasks.transition(done["id"], "completed", result={"report": "Done."})
    repeat = assign(e, question=question)
    assert repeat.status_code == 200
    assert repeat.json()["task"]["id"] == done["id"]
    assert repeat.json()["task"]["state"] == "completed"


def test_create_validates_input_and_membership(env):
    e = env
    assert assign(e, request="").status_code == 422
    assert assign(e, request="x" * 4001).status_code == 422
    assert assign(e, extra_field=1).status_code == 422
    body = {"workspace": e.workspace, "dot": e.dot, "request": "Hello"}
    assert call(e, "POST", "/api/buds/tasks", e.owner, json=body).status_code == 422
    assert assign(e, dot=str(uuid4())).status_code == 403
    assert assign(e, user=e.outsider).status_code == 403
    assert assign(e, request="key sk-proj-" + "A" * 48).status_code in (403, 422)
    assert e.tasks.listing(e.workspace, e.owner) == []


def test_other_member_cannot_read_private_task(env):
    e = env
    task = assign(e).json()["task"]
    for method, path in (
        ("GET", f"/api/buds/tasks/{task['id']}"),
        ("POST", f"/api/buds/tasks/{task['id']}/cancel"),
    ):
        result = call(e, method, path, e.member)
        assert result.status_code == 404, (path, result.text)
    listing = call(e, "GET", "/api/buds/tasks", e.member, params={"workspace": e.workspace})
    assert listing.json()["items"] == []
    outsider = call(e, "GET", f"/api/buds/tasks/{task['id']}", e.outsider)
    assert outsider.status_code in (403, 404)
    assert call(e, "GET", f"/api/buds/tasks/{uuid4()}", e.owner).status_code == 404
    assert e.tasks.get(task["id"])["state"] == "assigned"


def test_admin_sees_workspace_tasks(env):
    e = env
    first = assign(e).json()["task"]
    second = assign(e, user=e.member).json()["task"]
    listing = call(e, "GET", "/api/buds/tasks", e.admin, params={"workspace": e.workspace})
    assert {t["id"] for t in listing.json()["items"]} == {first["id"], second["id"]}
    assert call(e, "GET", f"/api/buds/tasks/{first['id']}", e.admin).status_code == 200
    cancelled = call(e, "POST", f"/api/buds/tasks/{first['id']}/cancel", e.admin)
    assert cancelled.status_code == 200
    assert e.tasks.get(first["id"])["state"] == "cancelled"
    other = str(uuid4())
    e.functions.roles[(other, e.admin)] = "admin"
    elsewhere = call(e, "GET", "/api/buds/tasks", e.admin, params={"workspace": other})
    assert elsewhere.json()["items"] == []


def awaiting(e, user=None):
    task = assign(e, user=user).json()["task"]
    worker = "worker-" + task["id"]
    while (leased := e.tasks.lease(worker)) and leased["id"] != task["id"]:
        worker += "+"
    e.tasks.transition(task["id"], "running", worker_id=worker)
    return task, e.tasks.request_approval(task["id"], 1, "Open a pull request", worker_id=worker)


def test_approve_by_admin_ok_by_member_denied(env):
    e = env
    task, approval = awaiting(e)
    detail = call(e, "GET", f"/api/buds/tasks/{task['id']}", e.owner).json()
    assert detail["task"]["state"] == "awaiting_approval"
    assert detail["approval"] == {
        "id": approval["id"],
        "step": 1,
        "preview": "Open a pull request",
        "state": "pending",
        "created": approval["created"],
        "card": None,
    }
    path = f"/api/buds/approvals/{approval['id']}"
    denied = call(e, "POST", path, e.member, json={"approve": True})
    assert denied.status_code == 403
    assert call(e, "POST", path, e.outsider, json={"approve": True}).status_code == 403
    assert call(e, "POST", path, e.admin, json={"approve": "yes"}).status_code == 422
    assert e.tasks.approval(approval["id"])["state"] == "pending"
    approved = call(e, "POST", path, e.admin, json={"approve": True})
    assert approved.status_code == 200, approved.text
    assert approved.json()["task"]["state"] == "running"
    assert e.tasks.approval(approval["id"])["decided_by"] == e.admin
    assert call(e, "POST", path, e.admin, json={"approve": True}).status_code == 409
    missing = call(e, "POST", f"/api/buds/approvals/{uuid4()}", e.admin, json={"approve": True})
    assert missing.status_code == 404

    _, own = awaiting(e)
    rejected = call(e, "POST", f"/api/buds/approvals/{own['id']}", e.owner, json={"approve": False})
    assert rejected.status_code == 200
    assert e.tasks.approval(own["id"])["state"] == "rejected"

    _, stale = awaiting(e)
    del e.functions.roles[(e.workspace, e.owner)]
    gone = call(e, "POST", f"/api/buds/approvals/{stale['id']}", e.admin, json={"approve": True})
    assert gone.status_code == 403


def test_disabled_flag_hides_endpoints(env):
    e = env
    task = assign(e).json()["task"]
    e.app.state.config.bud_tasks_enabled = False
    assert call(e, "GET", "/api/buds/features", e.owner).json() == {
        "tasks": False,
        "google_docs": False,
        "channel_tasks": False,
    }
    assert e.client.get("/api/buds/features").status_code == 403
    missing = e.client.get("/api/does-not-exist")
    requests = [
        (
            "POST",
            "/api/buds/tasks",
            {
                "json": {
                    "workspace": e.workspace,
                    "dot": e.dot,
                    "request": "x",
                    "question": str(uuid4()),
                }
            },
        ),
        ("GET", "/api/buds/tasks", {"params": {"workspace": e.workspace}}),
        ("GET", f"/api/buds/tasks/{task['id']}", {}),
        ("POST", f"/api/buds/tasks/{task['id']}/cancel", {}),
        ("POST", f"/api/buds/approvals/{uuid4()}", {"json": {"approve": True}}),
        ("GET", "/api/activity", {"params": {"workspace": e.workspace}}),
        (
            "POST",
            "/api/activity",
            {
                "json": {
                    "workspace": e.workspace,
                    "kind": "build_started",
                    "summary": "Build",
                    "refs": [],
                    "visible_to": "workspace",
                }
            },
        ),
    ]
    for method, path, kwargs in requests:
        result = call(e, method, path, e.owner, **kwargs)
        assert (result.status_code, result.json()) == (404, missing.json()), (path, result.text)
    assert e.tasks.get(task["id"])["state"] == "assigned"
    e.app.state.config.bud_tasks_enabled = True
    assert call(e, "GET", "/api/buds/features", e.owner).json() == {
        "tasks": True,
        "google_docs": False,
        "channel_tasks": False,
    }


def test_activity_post_only_build_kinds(env):
    e = env

    def post(user=None, **fields):
        body = {
            "workspace": e.workspace,
            "kind": "build_started",
            "summary": "Started the login page build",
            "refs": ["PR 12"],
            "visible_to": "workspace",
            **fields,
        }
        return call(e, "POST", "/api/activity", user or e.owner, json=body)

    for kind in ("task_assigned", "finding", "decision", "monitor_update"):
        assert post(kind=kind).status_code == 422
    assert post(actor_kind="bud").status_code == 422
    assert post(summary="").status_code == 422
    for scope in ("user:" + e.member, "channel:c-readable", "everyone"):
        assert post(visible_to=scope).status_code == 403
    assert post(user=e.outsider).status_code == 403
    shared = post()
    assert shared.status_code == 200, shared.text
    entry = shared.json()["entry"]
    assert (entry["actor_kind"], entry["actor"], entry["kind"]) == (
        "main",
        e.owner,
        "build_started",
    )
    private = post(
        kind="build_failed", summary="Login build failed on tests", visible_to="user:" + e.owner
    )
    assert private.status_code == 200
    assert post(kind="build_completed").status_code == 200
    e.activity.record(
        e.workspace, "bud", e.dot, "finding", "Login channel note", visible_to="channel:c-readable"
    )
    e.activity.record(
        e.workspace, "bud", e.dot, "finding", "Login hidden note", visible_to="channel:c-hidden"
    )

    mine = call(e, "GET", "/api/activity", e.owner, params={"workspace": e.workspace})
    summaries = [row["summary"] for row in mine.json()["items"]]
    assert "Login build failed on tests" in summaries
    assert "Login channel note" in summaries and "Login hidden note" not in summaries
    theirs = call(
        e, "GET", "/api/activity", e.member, params={"workspace": e.workspace, "q": "login"}
    )
    found = [row["summary"] for row in theirs.json()["items"]]
    assert "Started the login page build" in found
    assert "Login build failed on tests" not in found
    assert any("workspace_id=eq." + e.workspace in path for path in e.channel_calls)
    assert (
        call(e, "GET", "/api/activity", e.outsider, params={"workspace": e.workspace}).status_code
        == 403
    )


def running(e, task_id):
    worker = "worker-" + task_id
    while (leased := e.tasks.lease(worker)) and leased["id"] != task_id:
        worker += "+"
    e.tasks.transition(task_id, "running", worker_id=worker)
    return worker


def delegated(e, user=None, *, handoff=None):
    """A running task split into two parts: (parent, [child, child])."""
    helper = str(uuid4())
    e.functions.buds[helper] = {"id": helper, "workspace_id": e.workspace, "name": "Reviewer"}
    parent = assign(e, user=user).json()["task"]
    worker = running(e, parent["id"])
    e.tasks.set_fit(parent["id"], "collaborative", worker_id=worker)
    if handoff is not None:
        e.tasks.set_handoff(parent["id"], handoff, worker_id=worker)
    children = e.tasks.create_children(
        parent["id"],
        [
            {"dot": e.dot, "request": "Draft the page", "title": "Draft"},
            {"dot": helper, "request": "Review the page", "title": "Review"},
        ],
        worker_id=worker,
    )
    return parent, children, helper


def test_detail_includes_children_and_fit(env):
    e = env
    parent, children, helper = delegated(e)
    e.functions.team_calls.clear()
    detail = call(e, "GET", f"/api/buds/tasks/{parent['id']}", e.owner)
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["task"]["fit"] == "collaborative" and body["task"]["parent_id"] is None
    assert body["task"]["handoff"] is None and "handoff_note" not in body["task"]
    # Parts keep the order they were split in.
    draft, review = children
    assert body["children"] == [
        {"id": draft["id"], "dot": e.dot, "title": "Draft", "state": "assigned", "name": "Builder"},
        {
            "id": review["id"],
            "dot": helper,
            "title": "Review",
            "state": "assigned",
            "name": "Reviewer",
        },
    ]
    assert len(e.functions.team_calls) <= 1
    review = [c for c in children if c["dot"] == helper][0]
    child = call(e, "GET", f"/api/buds/tasks/{review['id']}", e.owner).json()
    assert child["task"]["parent_id"] == parent["id"] and child["children"] == []
    # A Bud deleted since the split has no name.
    e.functions.buds[helper]["deleted"] = True
    again = call(e, "GET", f"/api/buds/tasks/{parent['id']}", e.owner).json()
    assert {c["dot"]: c["name"] for c in again["children"]} == {e.dot: "Builder", helper: None}


def test_handoff_to_deleted_bud_is_nulled_with_note(env):
    e = env
    other = str(uuid4())
    e.functions.buds[other] = {"id": other, "workspace_id": e.workspace, "name": "Designer"}
    task = assign(e).json()["task"]
    worker = running(e, task["id"])
    handoff = {"target": other, "request": "Design the page", "context": "From the PR review"}
    e.tasks.set_handoff(task["id"], handoff, worker_id=worker)
    path = f"/api/buds/tasks/{task['id']}"
    e.functions.team_calls.clear()
    shown = call(e, "GET", path, e.owner).json()["task"]
    assert shown["handoff"] == handoff and shown["handoff_name"] == "Designer"
    assert "handoff_note" not in shown and len(e.functions.team_calls) == 1
    listed = call(e, "GET", "/api/buds/tasks", e.owner, params={"workspace": e.workspace})
    assert listed.json()["items"][0]["handoff_name"] == "Designer"

    e.functions.buds[other]["deleted"] = True
    for shown in (
        call(e, "GET", path, e.owner).json()["task"],
        call(e, "GET", "/api/buds/tasks", e.owner, params={"workspace": e.workspace}).json()[
            "items"
        ][0],
    ):
        assert shown["handoff"] == {**handoff, "target": None}
        assert shown["handoff_note"] == "That Bud is no longer in this workspace."
        assert "handoff_name" not in shown

    main = assign(e).json()["task"]
    worker = running(e, main["id"])
    e.tasks.set_handoff(main["id"], {"target": "main", "request": "Build it"}, worker_id=worker)
    e.functions.team_calls.clear()
    shown = call(e, "GET", f"/api/buds/tasks/{main['id']}", e.owner).json()["task"]
    assert shown["handoff"] == {"target": "main", "request": "Build it", "context": ""}
    assert "handoff_note" not in shown and "handoff_name" not in shown
    assert e.functions.team_calls == []
    assert call(e, "GET", path, e.member).status_code == 404


def test_listing_hides_children(env):
    e = env
    parent, children, _ = delegated(e)
    for user in (e.owner, e.admin):
        listing = call(e, "GET", "/api/buds/tasks", user, params={"workspace": e.workspace})
        assert [t["id"] for t in listing.json()["items"]] == [parent["id"]]
        assert "children" not in listing.json()["items"][0]
    # The worker still sees every task the person assigned.
    assert {t["id"] for t in e.tasks.listing(e.workspace, e.owner)} == {
        parent["id"],
        *(c["id"] for c in children),
    }


def test_member_cannot_read_others_children(env):
    e = env
    parent, children, _ = delegated(e)
    for child in children:
        path = f"/api/buds/tasks/{child['id']}"
        assert call(e, "GET", path, e.member).status_code == 404
        assert call(e, "POST", path + "/cancel", e.member).status_code == 404
        assert call(e, "GET", path, e.admin).status_code == 200
        assert call(e, "GET", path, e.owner).status_code == 200
    assert call(e, "GET", f"/api/buds/tasks/{parent['id']}", e.member).status_code == 404
    assert e.tasks.get(children[0]["id"])["state"] == "assigned"


def test_team_failure_fails_closed(env):
    e = env
    parent, children, _ = delegated(e)
    other = str(uuid4())
    task = assign(e).json()["task"]
    worker = running(e, task["id"])
    e.tasks.set_handoff(task["id"], {"target": other, "request": "Design it"}, worker_id=worker)

    def broken(**_kwargs):
        raise RuntimeError("secret backend detail")

    e.functions.bud_team_for_backend = broken
    detail = call(e, "GET", f"/api/buds/tasks/{parent['id']}", e.owner)
    assert detail.status_code == 200, detail.text
    assert [c["name"] for c in detail.json()["children"]] == [None, None]
    assert {c["id"] for c in detail.json()["children"]} == {c["id"] for c in children}
    shown = call(e, "GET", f"/api/buds/tasks/{task['id']}", e.owner)
    assert shown.status_code == 200, shown.text
    view = shown.json()["task"]
    assert view["handoff"]["target"] is None and "handoff_name" not in view
    assert view["handoff_note"] == "Could not check this Bud right now."
    assert "secret" not in shown.text
    listing = call(e, "GET", "/api/buds/tasks", e.owner, params={"workspace": e.workspace})
    assert listing.status_code == 200
    noted = [t for t in listing.json()["items"] if t["id"] == task["id"]][0]
    assert noted["handoff_note"] == "Could not check this Bud right now."


def test_admin_sees_child_and_handoff_name(env):
    e = env
    other = str(uuid4())
    e.functions.buds[other] = {"id": other, "workspace_id": e.workspace, "name": "Designer"}
    parent, children, _ = delegated(e, user=e.member)
    seen = call(e, "GET", f"/api/buds/tasks/{children[0]['id']}", e.admin)
    assert seen.status_code == 200 and seen.json()["task"]["parent_id"] == parent["id"]
    task = assign(e, user=e.member).json()["task"]
    worker = running(e, task["id"])
    e.tasks.set_handoff(task["id"], {"target": other, "request": "Design it"}, worker_id=worker)
    shown = call(e, "GET", f"/api/buds/tasks/{task['id']}", e.admin).json()["task"]
    assert shown["handoff_name"] == "Designer" and shown["handoff"]["target"] == other


def part_awaiting(e, user=None):
    """A split task whose second part (another Bud) asks for approval."""
    parent, children, helper = delegated(e, user=user)
    review = children[1]
    worker = running(e, review["id"])
    approval = e.tasks.request_approval(review["id"], 1, "Comment on the PR", worker_id=worker)
    return parent, review, approval


def test_parent_detail_shows_a_part_approval_with_its_bud(env):
    e = env
    parent, review, approval = part_awaiting(e)
    path = f"/api/buds/tasks/{parent['id']}"
    for user in (e.owner, e.admin):
        body = call(e, "GET", path, user).json()
        assert body["task"]["state"] == "waiting_for_children"
        assert body["approval"] == {
            "id": approval["id"],
            "step": 1,
            "preview": "Comment on the PR",
            "state": "pending",
            "created": approval["created"],
            "card": None,
            "task": review["id"],
            "name": "Reviewer",
        }
    assert call(e, "GET", path, e.member).status_code == 404
    assert call(e, "GET", path, e.outsider).status_code == 403
    # The part's own detail still shows its approval in the usual shape.
    own = call(e, "GET", f"/api/buds/tasks/{review['id']}", e.owner).json()["approval"]
    assert own["id"] == approval["id"] and "task" not in own


def test_no_part_approval_once_the_part_is_cancelled(env):
    e = env
    parent, review, _ = part_awaiting(e)
    # A cancelled part's approval is cancelled with it, so the parent shows none.
    e.tasks.cancel(review["id"], e.owner)
    body = call(e, "GET", f"/api/buds/tasks/{parent['id']}", e.owner).json()
    assert body["approval"] is None


def test_part_approval_decided_through_the_parent_view(env):
    e = env
    parent, review, approval = part_awaiting(e)
    path = f"/api/buds/approvals/{approval['id']}"
    assert call(e, "POST", path, e.member, json={"approve": True}).status_code == 403
    assert call(e, "POST", path, e.outsider, json={"approve": True}).status_code == 403
    assert e.tasks.approval(approval["id"])["state"] == "pending"
    approved = call(e, "POST", path, e.owner, json={"approve": True})
    assert approved.status_code == 200, approved.text
    assert e.tasks.approval(approval["id"])["decided_by"] == e.owner
    assert e.tasks.get(review["id"])["state"] == "running"
    after = call(e, "GET", f"/api/buds/tasks/{parent['id']}", e.owner).json()
    assert after["approval"] is None

    _, _, by_admin = part_awaiting(e)
    path = f"/api/buds/approvals/{by_admin['id']}"
    assert call(e, "POST", path, e.admin, json={"approve": False}).status_code == 200
    assert e.tasks.approval(by_admin["id"])["state"] == "rejected"


def test_primary_delegation_is_private_and_retries_do_not_restart_cancelled_task(env):
    e = env
    body = {
        "workspace": e.workspace,
        "dot": e.dot,
        "question": str(uuid4()),
        "request": "Compare the two approaches and return a recommendation.",
    }
    route = "/api/buds/tasks/delegate"
    refused = call(e, "POST", route, e.outsider, json=body)
    assert refused.status_code == 403
    assert e.channel_calls == []
    first = call(e, "POST", route, e.owner, json=body)
    assert first.status_code == 200, first.text
    task = first.json()["task"]
    assert e.channel_calls == ["/rest/v1/rpc/append_bud_message"]
    assert call(e, "GET", "/api/buds/tasks/" + task["id"], e.member).status_code == 404
    assert call(e, "POST", "/api/buds/tasks/" + task["id"] + "/cancel", e.owner).status_code == 200
    again = call(e, "POST", route, e.owner, json=body).json()["task"]
    assert again["id"] == task["id"] and again["state"] == "cancelled"


def test_detail_returns_cards_on_steps_and_the_approval(env):
    e = env
    task = assign(e).json()["task"]
    worker = "worker-" + task["id"]
    while (leased := e.tasks.lease(worker)) and leased["id"] != task["id"]:
        worker += "+"
    e.tasks.transition(task["id"], "running", worker_id=worker)
    card = {"kind": "google_doc", "file": "doc-1", "title": "Plan"}
    step = e.tasks.start_step(task["id"], "google_docs.edit", {"file": "doc-1"}, worker_id=worker)
    e.tasks.finish_step(step["id"], "done", summary="Edited", card=card, worker_id=worker)
    plain = e.tasks.start_step(task["id"], "github.pulls", {}, worker_id=worker)
    e.tasks.finish_step(plain["id"], "done", summary="Read", worker_id=worker)
    e.tasks.request_approval(
        task["id"], 3, "Edit document", worker_id=worker, card={**card, "change": "x"}, guard="r9"
    )

    detail = call(e, "GET", f"/api/buds/tasks/{task['id']}", e.owner).json()

    assert [s["card"] for s in detail["steps"]] == [card, None]
    assert detail["approval"]["card"] == {**card, "change": "x"}
    assert detail["approval"]["preview"] == "Edit document"
    assert "guard" not in detail["approval"] and "r9" not in json.dumps(detail)
