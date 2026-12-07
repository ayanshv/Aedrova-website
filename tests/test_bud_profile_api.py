"""Profile visibility and editing, with Bud-specific activity on SQLite."""

from uuid import uuid4

import pytest
from test_bud_task_api import (
    call,
    env,  # noqa: F401
)

PATH = "/api/buds/profile"


def get(e, user, **extra):
    return call(e, "GET", PATH, user, params={"workspace": e.workspace, "dot": e.dot, **extra})


def put(e, user, **extra):
    body = {
        "workspace": e.workspace,
        "dot": e.dot,
        "responsibilities": "Review open issues.",
        "style": "ask_writes",
        **extra,
    }
    return call(e, "PUT", PATH, user, json=body)


def test_member_can_read_but_not_edit(env):  # noqa: F811
    response = get(env, env.member)
    assert response.status_code == 200
    body = response.json()
    assert body["can_edit"] is False
    assert body["profile"]["responsibilities"] == ""
    assert body["profile"]["style"] == "ask_consequential"
    assert put(env, env.member).status_code == 403
    assert get(env, env.member).json() == body


@pytest.mark.parametrize("role", ["owner", "admin"])
def test_profile_permissions_are_current(env, role):  # noqa: F811
    env.functions.roles[env.workspace, env.admin] = role
    assert get(env, env.admin).json()["can_edit"] is True
    response = put(env, env.admin)
    assert response.status_code == 200
    assert response.json() == {
        "can_edit": True,
        "profile": {
            "workspace": env.workspace,
            "dot": env.dot,
            "responsibilities": "Review open issues.",
            "style": "ask_writes",
        },
    }
    env.functions.roles[env.workspace, env.admin] = "member"
    assert put(env, env.admin, responsibilities="Changed").status_code == 403
    assert get(env, env.member).json()["profile"] == response.json()["profile"]


def test_profile_hidden_when_missing_or_off(env):  # noqa: F811
    other = str(uuid4())
    env.functions.buds[other] = {"workspace_id": str(uuid4()), "id": other, "name": "Other"}
    for request in (get, put):
        assert request(env, env.outsider).status_code == 404
        assert request(env, env.admin, dot=other).status_code == 404
        assert request(env, env.admin, dot=str(uuid4())).status_code == 404
    env.functions.buds[env.dot]["deleted"] = True
    for request in (get, put):
        assert request(env, env.admin).status_code == 404
    env.functions.buds[env.dot]["deleted"] = False
    env.app.state.config.bud_tasks_enabled = False
    for request in (get, put):
        assert request(env, env.admin).status_code == 404


def test_profile_rejects_invalid_payload(env):  # noqa: F811
    for extra in (
        {"extra": True},
        {"style": "never"},
        {"responsibilities": "x" * 601},
        {"responsibilities": 12},
    ):
        assert put(env, env.admin, **extra).status_code == 422
    assert get(env, env.admin).json()["profile"]["responsibilities"] == ""


@pytest.mark.parametrize("q", ["", "release"])
def test_bud_activity_respects_visibility_and_filters_before_limit(env, q):  # noqa: F811
    e = env
    e.activity.clock = lambda: 100
    for summary, scope in (
        ("Release shared", "workspace"),
        ("Release private", "user:" + e.member),
        ("Release hidden", "user:" + e.owner),
        ("Release channel", "channel:c-readable"),
        ("Release inaccessible", "channel:c-hidden"),
    ):
        e.activity.record(e.workspace, "bud", e.dot, "finding", summary, visible_to=scope)
    e.activity.record(str(uuid4()), "bud", e.dot, "finding", "Release elsewhere")
    e.activity.record(e.workspace, "person", e.dot, "finding", "Release person")
    e.activity.clock = lambda: 101
    for _ in range(51):
        e.activity.record(e.workspace, "bud", str(uuid4()), "finding", "Release unrelated")
    params = {"workspace": e.workspace, "actor": e.dot, "q": q}
    rows = call(e, "GET", "/api/activity", e.member, params=params).json()["items"]
    assert {r["summary"] for r in rows} == {"Release shared", "Release private", "Release channel"}
    assert call(e, "GET", "/api/activity", e.outsider, params=params).status_code == 403
