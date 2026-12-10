"""Bud monitor (daily update) API over SQLite with a fake identity and authority."""

import time
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_bud_task_api import call
from test_bud_task_api import env as task_env  # noqa: F401  (fixture)

from aedrova_site.bud_tasks import schedule

REPO = "aedrova/site"
NOW = 1_796_400_000  # 2026-12-03 UTC


@pytest.fixture
def env(task_env):  # noqa: F811
    e = task_env
    e.functions.buds[e.dot]["version"] = 3
    e.monitors = e.app.state.bud_tasks.monitors
    e.monitors.clock = lambda: NOW
    connect(e, e.owner)
    connect(e, e.member)
    return e


def connect(e, user, provider="github", resource=REPO, **overrides):
    """A current workspace connection made by ``user``, as the connections API stores it.

    The workspace keeps one connection per resource; a second connect leaves the first."""
    store = e.app.state.store
    values = {
        "id": str(uuid4()),
        "workspace": e.workspace,
        "user_id": user,
        "provider": provider,
        "resource": resource,
        "secret": store.cipher.encrypt(b"token-value").decode(),
        "expires": int(time.time()) + 3600,
        "status": "Connected",
        "scopes": "",
        **overrides,
    }
    with store.tx() as db:
        db.execute(
            text(
                "INSERT INTO workspace_connections(id,workspace,provider,resource,"
                "connected_by,kind,secret,expires,status,scopes) VALUES(:id,:workspace,"
                ":provider,:resource,:user_id,'token',:secret,:expires,:status,:scopes) "
                "ON CONFLICT(workspace,provider,resource) DO NOTHING"
            ),
            values,
        )
    return values


def body(e, **overrides):
    return {
        "workspace": e.workspace,
        "dot": e.dot,
        "goals": "Open pull requests and failing builds",
        "sources": [{"provider": "github", "resource": REPO}],
        "local_time": "09:00",
        "tz": "UTC",
        "days": "daily",
        **overrides,
    }


def create(e, user=None, **overrides):
    return call(e, "POST", "/api/buds/monitors", user or e.owner, json=body(e, **overrides))


def made(e, user=None, **overrides):
    response = create(e, user, **overrides)
    assert response.status_code == 200, response.text
    return response.json()["monitor"]


def listing(e, user, **params):
    response = call(
        e, "GET", "/api/buds/monitors", user, params={"workspace": e.workspace, **params}
    )
    assert response.status_code == 200, response.text
    return response.json()["items"]


def iso(epoch):
    return schedule.as_utc(epoch).strftime("%Y-%m-%dT%H:%M:%SZ")


def test_create_validates_time_tz_sources(env):
    e = env
    monitor = made(e)
    assert set(monitor) == {
        "id",
        "dot",
        "goals",
        "sources",
        "days",
        "local_time",
        "tz",
        "enabled",
        "next_run",
        "last_status",
        "last_task_state",
        "paused_reason",
        "owner",
        "mine",
        "last_local_date",
    }
    assert monitor["owner"] == e.owner and monitor["mine"] is True
    assert monitor["last_local_date"] is None
    assert monitor["dot"] == e.dot and monitor["enabled"] is True
    assert monitor["sources"] == [
        {"provider": "github", "resource": REPO, "available": True, "reason": None, "fix": None}
    ]
    first_run = schedule.next_run("09:00", "UTC", "daily", NOW)
    assert monitor["next_run"] == iso(int(first_run.timestamp()))
    assert monitor["last_status"] is None and monitor["last_task_state"] is None
    stored = e.monitors.get(monitor["id"])
    assert stored["owner"] == e.owner and stored["billing_workspace"] == "bill-" + e.workspace

    for bad in ({"local_time": "9am"}, {"local_time": "24:00"}, {"days": "weekends"}):
        response = create(e, e.member, **bad)
        assert response.status_code == 422, response.text
        assert response.json()["error"]
    zone = create(e, e.member, tz="Mars/Olympus")
    assert zone.status_code == 422 and zone.json()["error"] == "Choose a valid timezone."
    missing_tz = body(e)
    del missing_tz["tz"]
    assert call(e, "POST", "/api/buds/monitors", e.member, json=missing_tz).status_code == 422
    extra = call(e, "POST", "/api/buds/monitors", e.member, json={**body(e), "owner": e.admin})
    assert extra.status_code == 422

    # Only a source connected in this workspace right now can be chosen.
    other = create(e, e.member, sources=[{"provider": "github", "resource": "someone/else"}])
    assert other.status_code == 422
    assert "Connect GitHub in workspace apps" in other.json()["error"]
    # The connection belongs to the workspace, so the admin may use it too.
    assert create(e, e.admin).status_code == 200
    assert listing(e, e.member) == []

    # One daily update per Bud per person.
    again = create(e)
    assert again.status_code == 409
    assert again.json()["error"] == "This Bud already has a daily update. Edit it instead."
    assert again.json()["id"] == monitor["id"]

    # A source that later lapses is shown as unavailable with its plain fix.
    with e.app.state.store.tx() as db:
        lapse = text("UPDATE workspace_connections SET status='Needs authorization'")
        db.execute(lapse)
    [shown] = listing(e, e.owner)
    assert shown["sources"] == [
        {
            "provider": "github",
            "resource": REPO,
            "available": False,
            "reason": "needs authorization",
            "fix": "Reconnect GitHub in workspace apps",
        }
    ]

    # Someone outside the workspace is refused.
    assert create(e, e.outsider).status_code == 403


def test_member_cannot_see_others_monitors(env):
    e = env
    mine = made(e)
    assert [m["id"] for m in listing(e, e.owner)] == [mine["id"]]
    assert listing(e, e.member) == []
    assert listing(e, e.owner, dot=str(uuid4())) == []
    assert [m["id"] for m in listing(e, e.owner, dot=e.dot)] == [mine["id"]]
    path = f"/api/buds/monitors/{mine['id']}"
    assert call(e, "PATCH", path, e.member, json={"enabled": False}).status_code == 404
    assert call(e, "DELETE", path, e.member).status_code == 404
    assert call(e, "POST", path + "/run", e.member).status_code == 404
    # Someone outside the workspace cannot tell a real daily update from an unknown id.
    for method, url in (("PATCH", path), ("DELETE", path), ("POST", path + "/run")):
        kwargs = {"json": {"enabled": False}} if method == "PATCH" else {}
        hidden = call(e, method, url, e.outsider, **kwargs)
        unknown = call(e, method, url.replace(mine["id"], str(uuid4())), e.outsider, **kwargs)
        assert hidden.status_code == unknown.status_code == 404
        assert hidden.json() == unknown.json()
    assert call(e, "PATCH", f"/api/buds/monitors/{uuid4()}", e.owner, json={}).status_code == 404
    assert e.monitors.get(mine["id"])["enabled"] is True


def test_admin_sees_and_disables(env):
    e = env
    mine = made(e)
    theirs = made(e, e.member)
    assert {m["id"] for m in listing(e, e.admin)} == {mine["id"], theirs["id"]}
    path = f"/api/buds/monitors/{mine['id']}"
    off = call(e, "PATCH", path, e.admin, json={"enabled": False})
    assert off.status_code == 200, off.text
    assert off.json()["monitor"]["enabled"] is False
    # The admin sees the owner's sources as the owner's connections make them.
    assert off.json()["monitor"]["sources"][0]["available"] is True

    e.monitors.set_enabled(mine["id"], e.owner, True)
    e.monitors.pause(mine["id"], "This Bud is no longer available.")
    paused = listing(e, e.owner, dot=e.dot)[0]
    assert paused["paused_reason"] == "This Bud is no longer available."
    back = call(e, "PATCH", path, e.owner, json={"enabled": True})
    assert back.status_code == 200
    assert back.json()["monitor"]["paused_reason"] is None
    assert back.json()["monitor"]["enabled"] is True


def test_admin_can_only_stop_or_delete_a_teammates_daily_update(env):
    e = env
    theirs = made(e, e.member)
    path = f"/api/buds/monitors/{theirs['id']}"
    only = "Only the person who set this up can change it."
    for change in (
        {"goals": "Admin wording"},
        {"local_time": "07:00"},
        {"tz": "Asia/Tokyo"},
        {"days": "weekdays"},
        {"enabled": True},
        {"goals": "Admin wording", "enabled": False},
    ):
        refused = call(e, "PATCH", path, e.admin, json=change)
        assert refused.status_code == 403, refused.text
        assert refused.json() == {"error": only}
    kept = e.monitors.get(theirs["id"])
    assert kept["goals"] == theirs["goals"] and kept["tz"] == "UTC" and kept["enabled"] is True
    stopped = call(e, "PATCH", path, e.admin, json={"enabled": False})
    assert stopped.status_code == 200 and stopped.json()["monitor"]["enabled"] is False
    assert call(e, "PATCH", path, e.admin, json={"enabled": True}).status_code == 403
    # The person who set it up can still change it and turn it back on.
    back = call(e, "PATCH", path, e.member, json={"enabled": True, "goals": "Builds only"})
    assert back.status_code == 200 and back.json()["monitor"]["goals"] == "Builds only"
    assert call(e, "DELETE", path, e.admin).json() == {"deleted": True}


def test_patch_recomputes_next_run_for_new_tz(env):
    e = env
    monitor = made(e)
    path = f"/api/buds/monitors/{monitor['id']}"
    tokyo = call(e, "PATCH", path, e.owner, json={"tz": "Asia/Tokyo"})
    assert tokyo.status_code == 200, tokyo.text
    updated = tokyo.json()["monitor"]
    expected = int(schedule.next_run("09:00", "Asia/Tokyo", "daily", NOW).timestamp())
    assert updated["tz"] == "Asia/Tokyo" and updated["next_run"] == iso(expected)
    assert updated["next_run"] != monitor["next_run"]
    assert e.monitors.get(monitor["id"])["billing_workspace"] == "bill-" + e.workspace

    change = {"goals": "Only failing builds", "days": "weekdays"}
    goals = call(e, "PATCH", path, e.owner, json=change)
    assert goals.status_code == 200
    assert goals.json()["monitor"]["goals"] == "Only failing builds"
    assert goals.json()["monitor"]["days"] == "weekdays"

    bad = call(e, "PATCH", path, e.owner, json={"tz": "Nowhere/Place"})
    assert bad.status_code == 422 and bad.json()["error"] == "Choose a valid timezone."
    unknown = call(e, "PATCH", path, e.owner, json={"billing_workspace": "x"})
    assert unknown.status_code == 422
    unconnected = call(
        e, "PATCH", path, e.owner, json={"sources": [{"provider": "notion", "resource": "x"}]}
    )
    assert unconnected.status_code == 422
    assert "Connect Notion in workspace apps" in unconnected.json()["error"]
    assert e.monitors.get(monitor["id"])["sources"] == [{"provider": "github", "resource": REPO}]


def test_delete_cancels_waiting_task(env):
    e = env
    monitor = made(e)
    ran = call(e, "POST", f"/api/buds/monitors/{monitor['id']}/run", e.owner)
    assert ran.status_code == 200, ran.text
    task = ran.json()["task"]
    assert task["state"] == "assigned"
    gone = call(e, "DELETE", f"/api/buds/monitors/{monitor['id']}", e.owner)
    assert gone.status_code == 200 and gone.json() == {"deleted": True}
    assert e.tasks.get(task["id"])["state"] == "cancelled"
    with pytest.raises(LookupError):
        e.monitors.get(monitor["id"])
    assert listing(e, e.owner) == []
    assert call(e, "DELETE", f"/api/buds/monitors/{monitor['id']}", e.owner).status_code == 404


def test_run_now_is_rate_limited_and_keeps_daily_slot(env):
    e = env
    monitor = made(e)
    before = e.monitors.get(monitor["id"])
    path = f"/api/buds/monitors/{monitor['id']}/run"
    first = call(e, "POST", path, e.owner)
    assert first.status_code == 200, first.text
    task = e.tasks.get(first.json()["task"]["id"])
    assert task["origin"] == "monitor" and task["reply_to"] is None
    assert task["assigned_by"] == e.owner and task["dot"] == e.dot
    assert task["request"] == "Daily update: Open pull requests and failing builds"
    assert task["title"] == "Builder daily update"
    assert task["billing_workspace"] == "bill-" + e.workspace
    assert task["run_key"].startswith(monitor["id"] + ":manual:")
    after = e.monitors.get(monitor["id"])
    assert after["next_run"] == before["next_run"]
    assert after["last_local_date"] is None and after["last_task"] is None
    assert first.json()["monitor"]["id"] == monitor["id"]

    for _ in range(2):
        assert call(e, "POST", path, e.owner).status_code == 200
    limited = call(e, "POST", path, e.owner)
    assert limited.status_code == 429

    # The day's scheduled run can still be claimed.
    local = schedule.local_date(before["next_run"], "UTC")
    assert e.monitors.claim_run(monitor["id"], local, before["next_run"]) is True


def test_run_now_works_while_off_but_not_paused_or_departed(env):
    e = env
    monitor = made(e)
    path = f"/api/buds/monitors/{monitor['id']}/run"
    e.monitors.set_enabled(monitor["id"], e.owner, False)
    off = call(e, "POST", path, e.owner)
    assert off.status_code == 200, off.text
    assert off.json()["task"]["state"] == "assigned"
    assert e.monitors.get(monitor["id"])["enabled"] is False
    e.monitors.set_enabled(monitor["id"], e.owner, True)
    e.monitors.pause(monitor["id"], "Paused for a reason.")
    paused = call(e, "POST", path, e.owner)
    assert paused.status_code == 409 and paused.json()["error"]
    e.monitors.set_enabled(monitor["id"], e.owner, True)
    del e.functions.roles[(e.workspace, e.owner)]
    departed = call(e, "POST", path, e.admin)
    assert departed.status_code == 403
    assert departed.json()["error"] == "The person who set this up is no longer a member."
    assert len(e.tasks.listing(e.workspace, e.owner)) == 1


def test_run_now_limits_per_monitor_and_workspace(env, monkeypatch):
    e = env
    monitor = made(e)
    path = f"/api/buds/monitors/{monitor['id']}/run"
    store = e.app.state.store
    limits, original = [], store.rate_limit

    def spy(key, limit=60, seconds=60):
        limits.append((key, limit, seconds))
        return original(key, limit=limit, seconds=seconds)

    monkeypatch.setattr(store, "rate_limit", spy)
    for _ in range(3):
        assert call(e, "POST", path, e.owner).status_code == 200
    # The admin has their own per-person allowance, but this daily update has used its 3.
    assert call(e, "POST", path, e.admin).status_code == 429
    keys = {(key, limit, seconds) for key, limit, seconds in limits if "monitor-run" in key}
    assert keys == {
        ("bud-monitor-run:" + e.owner, 3, 3600),
        ("bud-monitor-run:" + e.admin, 3, 3600),
        ("bud-monitor-run-monitor:" + monitor["id"], 3, 3600),
        ("bud-monitor-run-workspace:" + e.workspace, 20, 3600),
    }


def test_create_race_returns_the_existing_id(env, monkeypatch):
    e = env
    first = made(e)
    # Both requests passed the early check: the store's unique index decides.
    monkeypatch.setattr(e.monitors, "listing", lambda *args, **kwargs: [])
    again = create(e)
    assert again.status_code == 409
    assert again.json() == {
        "error": "This Bud already has a daily update. Edit it instead.",
        "id": first["id"],
    }


def test_patch_saves_nothing_when_turning_on_fails(env, monkeypatch):
    e = env
    monitor = made(e)
    e.monitors.set_enabled(monitor["id"], e.owner, False)

    def broken(*_args):
        raise ValueError("No scheduled run in the next two weeks.")

    monkeypatch.setattr(schedule, "next_run", broken)
    path = f"/api/buds/monitors/{monitor['id']}"
    response = call(e, "PATCH", path, e.owner, json={"goals": "Changed", "enabled": True})
    assert response.status_code == 422
    kept = e.monitors.get(monitor["id"])
    assert kept["goals"] == monitor["goals"] and kept["enabled"] is False


def test_flag_off_404(env):
    e = env
    monitor = made(e)
    e.app.state.config.bud_tasks_enabled = False
    missing = e.client.get("/api/does-not-exist")
    path = f"/api/buds/monitors/{monitor['id']}"
    for method, url, kwargs in (
        ("POST", "/api/buds/monitors", {"json": body(e)}),
        ("GET", "/api/buds/monitors", {"params": {"workspace": e.workspace}}),
        ("PATCH", path, {"json": {"enabled": False}}),
        ("DELETE", path, {}),
        ("POST", path + "/run", {}),
    ):
        response = call(e, method, url, e.owner, **kwargs)
        assert response.status_code == missing.status_code == 404, (method, url)
        assert response.json() == missing.json()
    assert e.monitors.get(monitor["id"])["enabled"] is True


def test_goals_credentials_rejected(env):
    e = env
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    response = create(e, goals="Watch the repo with token " + secret)
    assert response.status_code == 403, response.text
    assert secret not in response.text
    assert listing(e, e.owner) == []
    monitor = made(e)
    patch = call(e, "PATCH", f"/api/buds/monitors/{monitor['id']}", e.owner, json={"goals": secret})
    assert patch.status_code == 403
    assert e.monitors.get(monitor["id"])["goals"] == "Open pull requests and failing builds"


def test_view_says_whose_daily_update_it_is_and_when_it_last_ran(env):
    e = env
    mine = made(e)
    theirs = made(e, e.member)
    e.monitors.record_run(mine["id"], "2026-12-06", status="created")
    [own] = listing(e, e.owner)
    assert own["owner"] == e.owner and own["mine"] is True
    assert own["last_local_date"] == "2026-12-06"
    seen = {m["id"]: m for m in listing(e, e.admin)}
    assert seen[mine["id"]]["mine"] is False and seen[mine["id"]]["owner"] == e.owner
    assert seen[theirs["id"]]["mine"] is False and seen[theirs["id"]]["owner"] == e.member
    off = call(e, "PATCH", f"/api/buds/monitors/{theirs['id']}", e.admin, json={"enabled": False})
    assert off.json()["monitor"]["mine"] is False
    [member_own] = listing(e, e.member)
    assert member_own["mine"] is True and member_own["last_local_date"] is None


def test_view_checks_mcp_sources_by_connection_status_without_asking_the_vendor(env, monkeypatch):
    from aedrova_site.bud_tools.mcp import client

    e = env
    e.app.state.config.linear_mcp = True
    asked = []
    monkeypatch.setattr(client.McpClient, "list_tools", lambda self: asked.append(1) or [])
    connect(e, e.owner, provider="linear", resource="workspace")
    monitor = made(e, sources=[{"provider": "linear", "resource": "workspace"}])
    assert asked == []
    assert monitor["sources"][0]["available"] is True
    with e.app.state.store.tx() as db:
        db.execute(
            text(
                "UPDATE workspace_connections SET status='Needs authorization' "
                "WHERE provider='linear'"
            )
        )
    [view] = listing(e, e.owner)
    assert asked == []
    assert view["sources"][0]["available"] is False
    assert view["sources"][0]["reason"] == "needs authorization"
