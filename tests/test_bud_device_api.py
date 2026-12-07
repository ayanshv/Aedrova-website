"""Device channel API: heartbeat, claim and result, over SQLite with a fake identity."""

from uuid import uuid4

import pytest
from test_bud_task_api import assign, call
from test_bud_task_api import env as task_env  # noqa: F401  (fixture)

DEVICE = "device-owner-1"


@pytest.fixture
def env(task_env):  # noqa: F811
    e = task_env
    e.devices = e.app.state.bud_tasks.devices
    return e


def task_for(e, user, title="Check the pricing page"):
    response = assign(e, user, title=title)
    assert response.status_code == 200, response.text
    return response.json()["task"]


def enqueue(e, task, action="open", args=None, key=None):
    return e.devices.enqueue(
        task["id"],
        task["workspace"],
        task["assigned_by"],
        action,
        {"url": "https://example.com/"} if args is None else args,
        key or str(uuid4()),
    )


def claim(e, user, device=DEVICE):
    return call(e, "POST", "/api/buds/device/claim", user, json={"device_id": device})


def result(e, user, step_id, device=DEVICE, ok=True, text="Example Domain"):
    return call(
        e,
        "POST",
        f"/api/buds/device/steps/{step_id}/result",
        user,
        json={"device_id": device, "ok": ok, "result": text},
    )


def test_heartbeat_marks_online(env):
    e = env
    assert e.devices.online(e.owner) is False
    response = call(e, "POST", "/api/buds/device/heartbeat", e.owner, json={"device_id": DEVICE})
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert e.devices.online(e.owner) is True and e.devices.online(e.member) is False
    for bad in (
        {"device_id": "short"},
        {"device_id": "a b c d e f g"},
        {},
        {"device_id": DEVICE, "x": 1},
    ):
        assert call(e, "POST", "/api/buds/device/heartbeat", e.owner, json=bad).status_code == 422


def test_heartbeat_records_the_workspace_open_in_the_app(env):
    e = env
    body = {"device_id": DEVICE, "workspace": e.workspace}
    response = call(e, "POST", "/api/buds/device/heartbeat", e.owner, json=body)
    assert response.status_code == 200 and response.json() == {"ok": True}
    assert e.devices.online(e.owner, e.workspace) is True
    assert e.devices.online(e.owner, str(uuid4())) is False
    bad = {"device_id": DEVICE, "workspace": "not-a-uuid"}
    assert call(e, "POST", "/api/buds/device/heartbeat", e.owner, json=bad).status_code == 422


def test_heartbeat_for_a_workspace_the_person_is_not_in_is_ignored(env):
    e = env
    body = {"device_id": "device-outsider", "workspace": e.workspace}
    response = call(e, "POST", "/api/buds/device/heartbeat", e.outsider, json=body)
    assert response.status_code == 403
    assert e.devices.online(e.outsider, e.workspace) is False
    assert e.devices.online(e.outsider) is False


def test_heartbeat_when_membership_cannot_be_checked_is_not_recorded(env, monkeypatch):
    e = env

    def broken(workspace, user):
        raise RuntimeError("down")

    monkeypatch.setattr(e.app.state.bud_tasks.authority, "role", broken)
    body = {"device_id": DEVICE, "workspace": e.workspace}
    response = call(e, "POST", "/api/buds/device/heartbeat", e.owner, json=body)
    assert response.status_code == 503
    assert e.devices.online(e.owner) is False


def test_claim_returns_only_the_callers_steps(env):
    e = env
    mine = task_for(e, e.owner, title="  Check   the pricing page  ")
    step = enqueue(e, mine)
    for outsider in (e.member, e.admin, e.outsider):
        response = claim(e, outsider, "device-outsider")
        assert response.status_code == 200 and response.json() == {"step": None}
    response = claim(e, e.owner)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "step": {
            "id": step["id"],
            "action": "open",
            "args": {"url": "https://example.com/"},
            "task_title": "Check the pricing page",
        }
    }
    assert claim(e, e.owner, "device-owner-2").json() == {"step": None}


def test_result_flow_and_other_device_refused(env):
    e = env
    step = enqueue(e, task_for(e, e.owner))
    path_id = step["id"]
    assert result(e, e.owner, path_id).status_code == 409  # not claimed
    claim(e, e.owner)
    assert result(e, e.owner, path_id, device="device-owner-2").status_code == 409
    assert result(e, e.member, path_id, device="device-member-1").status_code == 404
    assert result(e, e.owner, str(uuid4())).status_code == 404
    done = result(e, e.owner, path_id)
    assert done.status_code == 200 and done.json() == {"ok": True}
    again = result(e, e.owner, path_id, ok=False, text="changed")
    assert again.status_code == 200
    stored = e.devices.get(path_id)
    assert stored["state"] == "done" and stored["result"] == "Example Domain"
    assert result(e, e.owner, path_id, text="x" * 12_001).status_code == 422
    strict = call(
        e,
        "POST",
        f"/api/buds/device/steps/{path_id}/result",
        e.owner,
        json={"device_id": DEVICE, "ok": "yes", "result": ""},
    )
    assert strict.status_code == 422


def test_rate_limits(env):
    e = env
    for _ in range(4):
        response = call(
            e, "POST", "/api/buds/device/heartbeat", e.owner, json={"device_id": DEVICE}
        )
        assert response.status_code == 200
    limited = call(e, "POST", "/api/buds/device/heartbeat", e.owner, json={"device_id": DEVICE})
    assert limited.status_code == 429
    # A second device of the same person still has its own heartbeat budget.
    other = call(
        e, "POST", "/api/buds/device/heartbeat", e.owner, json={"device_id": "device-owner-2"}
    )
    assert other.status_code == 200

    for _ in range(30):
        assert claim(e, e.member, "device-member-1").status_code == 200
    assert claim(e, e.member, "device-member-1").status_code == 429


def test_flag_off_404(env):
    e = env
    step = enqueue(e, task_for(e, e.owner))
    e.app.state.config.bud_tasks_enabled = False
    missing = e.client.get("/api/does-not-exist")
    for url, body in (
        ("/api/buds/device/heartbeat", {"device_id": DEVICE}),
        ("/api/buds/device/claim", {"device_id": DEVICE}),
        (
            f"/api/buds/device/steps/{step['id']}/result",
            {"device_id": DEVICE, "ok": True, "result": ""},
        ),
    ):
        response = call(e, "POST", url, e.owner, json=body)
        assert response.status_code == missing.status_code == 404, url
        assert response.json() == missing.json()
    assert e.devices.get(step["id"])["state"] == "pending"
    assert e.devices.online(e.owner) is False


def test_anonymous_refused(env):
    e = env
    response = e.client.post("/api/buds/device/claim", json={"device_id": DEVICE})
    assert response.status_code in (401, 403)


def test_departed_member_gets_no_step(env):
    e = env
    step = enqueue(e, task_for(e, e.member))
    del e.functions.roles[(e.workspace, e.member)]
    response = claim(e, e.member, "device-member-1")
    assert response.status_code == 200 and response.json() == {"step": None}
    assert e.devices.get(step["id"])["state"] == "expired"


def test_membership_check_failure_hands_out_nothing(env):
    e = env
    step = enqueue(e, task_for(e, e.owner))

    def broken(workspace, user):
        raise RuntimeError("backend down")

    e.app.state.bud_tasks.authority.role = broken
    response = claim(e, e.owner)
    assert response.status_code == 200 and response.json() == {"step": None}
    assert e.devices.get(step["id"])["state"] == "pending"


def test_cancelled_task_step_not_handed_out(env):
    e = env
    task = task_for(e, e.owner)
    step = enqueue(e, task)
    assert call(e, "POST", f"/api/buds/tasks/{task['id']}/cancel", e.owner).status_code == 200
    assert claim(e, e.owner).json() == {"step": None}
    assert e.devices.get(step["id"])["state"] == "expired"


def scoped_claim(e, workspace):
    return call(
        e,
        "POST",
        "/api/buds/device/claim",
        e.owner,
        json={"device_id": DEVICE, "workspace": workspace},
    )


def test_scoped_claim_filters_before_leasing_and_identifies_task(env):
    e = env
    task = task_for(e, e.owner)
    step = enqueue(e, task)
    other = str(uuid4())
    e.functions.roles[(other, e.owner)] = "member"
    assert scoped_claim(e, other).json() == {"step": None}
    assert e.devices.get(step["id"])["state"] == "pending"
    assert scoped_claim(e, "bad").status_code == 422
    claimed = scoped_claim(e, e.workspace).json()["step"]
    assert claimed["workspace"] == e.workspace and claimed["task_id"] == task["id"]
    assert claimed["id"] == step["id"]
    stored = e.devices.get(step["id"])
    assert stored["claimed_until"] - stored["updated"] >= 150


def test_scoped_claim_does_not_start_without_delivery_time(env):
    e = env
    task = task_for(e, e.owner)
    step = enqueue(e, task)
    e.devices.clock = lambda: step["created"] + 480
    assert scoped_claim(e, e.workspace).json() == {"step": None}
    assert e.devices.get(step["id"])["state"] == "pending"


def test_waiting_detail_tracks_assigners_device(env):
    e = env
    task = task_for(e, e.owner)
    path = f"/api/buds/tasks/{task['id']}"
    e.tasks.lease("worker")
    e.tasks.transition(task["id"], "running")
    e.tasks.transition(task["id"], "waiting_for_app")
    e.devices.beat(e.admin, DEVICE)
    assert call(e, "GET", path, e.owner).json()["task"]["device_online"] is False
    e.devices.beat(e.owner, DEVICE, workspace=str(uuid4()))  # open on another workspace
    assert call(e, "GET", path, e.owner).json()["task"]["device_online"] is False
    e.devices.beat(e.owner, DEVICE, workspace=e.workspace)
    assert call(e, "GET", path, e.owner).json()["task"]["device_online"] is True
    assert call(e, "GET", path, e.member).status_code == 404
