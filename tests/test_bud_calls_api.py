"""The Bud call API over the real SQL functions: the caller's token decides who they are."""

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from test_bud_calls_sql import Refused, db, w  # noqa: F401

from aedrova_site.app import create_app
from aedrova_site.bud_tasks.calls import STATUS, CallRefused, supabase_rpc
from aedrova_site.config import Config


@pytest.fixture
def api(tmp_path, w):  # noqa: F811
    app = create_app(Config(database=f"sqlite:///{tmp_path / 'calls.db'}"))
    app.state.config.personal_bud_calls = True

    def rpc(name, token, data):
        try:
            return w.db.rpc(token, name, data)
        except Refused as error:
            raise CallRefused(error.message, STATUS[error.code]) from error

    app.state.bud_calls_rpc = rpc
    with TestClient(app) as client:
        client.world = w
        yield client
    app.state.store.engine.dispose()


def send(api, method, path, user, **kwargs):
    return api.request(method, path, headers={"authorization": "Bearer " + str(user)}, **kwargs)


def body(w, **extra):  # noqa: F811
    return {
        "id": str(uuid4()),
        "workspace": str(w.ws),
        "channel": str(w.general),
        "bud": str(w.bud["owner"]),
        "prompt": "Write the weekly report",
        **extra,
    }


def test_owner_call_draft_post_flow(api):
    w = api.world  # noqa: F811
    made = send(api, "POST", "/api/buds/calls", w.owner, json=body(w))
    assert made.status_code == 200
    call = made.json()["call"]
    assert call["state"] == "drafting"
    path = "/api/buds/calls/" + call["id"]
    drafted = send(api, "POST", path + "/draft", w.owner, json={"draft": "Here is the report"})
    assert drafted.json()["call"]["state"] == "ready"
    assert send(api, "GET", path, w.owner).json()["call"]["draft"] == "Here is the report"
    first = send(api, "POST", path + "/post", w.owner)
    second = send(api, "POST", path + "/post", w.owner)
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() and first.json()["call"]["state"] == "posted"


def test_non_owner_is_refused_by_the_server_with_the_rule(api):
    w = api.world  # noqa: F811
    response = send(api, "POST", "/api/buds/calls", w.teammate, json=body(w))
    assert response.status_code == 403
    assert response.json() == {"error": "Only Ada Lovelace can call this Bud"}


def test_guest_is_refused(api):
    w = api.world  # noqa: F811
    response = send(api, "POST", "/api/buds/calls", w.guest, json=body(w, bud=str(w.bud["guest"])))
    assert response.status_code == 403


def test_teammate_cannot_read_or_act_on_the_call(api):
    w = api.world  # noqa: F811
    call = send(api, "POST", "/api/buds/calls", w.owner, json=body(w)).json()["call"]
    path = "/api/buds/calls/" + call["id"]
    send(api, "POST", path + "/draft", w.owner, json={"draft": "Private"})
    for method, suffix in (("GET", ""), ("POST", "/post"), ("POST", "/discard")):
        response = send(api, method, path + suffix, w.teammate)
        assert response.status_code == 404 and "Private" not in response.text
    assert send(api, "POST", path + "/draft", w.teammate, json={"draft": "x"}).status_code == 404


def test_discard_and_post_state_rules(api):
    w = api.world  # noqa: F811
    call = send(api, "POST", "/api/buds/calls", w.owner, json=body(w)).json()["call"]
    path = "/api/buds/calls/" + call["id"]
    assert send(api, "POST", path + "/post", w.owner).status_code == 409  # not ready
    send(api, "POST", path + "/draft", w.owner, json={"draft": "D"})
    assert send(api, "POST", path + "/discard", w.owner).json()["call"]["state"] == "discarded"
    assert send(api, "POST", path + "/post", w.owner).status_code == 409


def test_draft_needs_exactly_one_of_draft_or_error(api):
    w = api.world  # noqa: F811
    call = send(api, "POST", "/api/buds/calls", w.owner, json=body(w)).json()["call"]
    path = "/api/buds/calls/" + call["id"] + "/draft"
    assert send(api, "POST", path, w.owner, json={}).status_code == 422
    assert send(api, "POST", path, w.owner, json={"draft": "a", "error": "b"}).status_code == 422
    failed = send(api, "POST", path, w.owner, json={"error": "No Gmail"})
    assert failed.json()["call"]["state"] == "failed"


def test_credentials_are_refused_before_the_database(api):
    w = api.world  # noqa: F811
    secret = "sk-ant-" + "a" * 40
    assert (
        send(api, "POST", "/api/buds/calls", w.owner, json=body(w, prompt=secret)).status_code
        == 422
    )


def test_mention_by_non_owner_returns_notice_and_starts_nothing(api):
    w = api.world  # noqa: F811
    request = {"workspace": str(w.ws), "bud": str(w.bud["owner"])}
    other = send(api, "POST", "/api/buds/calls/mention", w.teammate, json=request).json()
    assert other["mention"]["allowed"] is False
    assert other["mention"]["notice"] == "Only Ada Lovelace can call this Bud."
    mine = send(api, "POST", "/api/buds/calls/mention", w.owner, json=request).json()
    assert mine["mention"] == {"bud": True, "allowed": True}
    count = w.db.admin(
        "select count(*) from aedrova_private.bud_calls where workspace_id=%s", w.ws
    )[0][0]
    assert count == 0


def test_routes_are_off_by_default_and_need_sign_in(api):
    w = api.world  # noqa: F811
    api.app.state.config.personal_bud_calls = False
    assert send(api, "POST", "/api/buds/calls", w.owner, json=body(w)).status_code == 404
    api.app.state.config.personal_bud_calls = True
    assert api.post("/api/buds/calls", json=body(w)).status_code in (401, 403)


def test_supabase_rpc_uses_the_callers_token_and_maps_refusals():
    seen = []

    def handler(request):
        seen.append((request.url.path, request.headers["authorization"]))
        if request.url.path.endswith("create_bud_call"):
            return httpx.Response(
                400, json={"code": "BC403", "message": "Only Ada can call this Bud"}
            )
        if request.url.path.endswith("/bud_call"):
            return httpx.Response(400, json={"code": "XX000", "message": "internal detail"})
        return httpx.Response(200, json={"ok": True})

    identity = SimpleNamespace(
        config=SimpleNamespace(supabase_url="https://x.test", supabase_key="anon"),
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    rpc = supabase_rpc(identity)
    assert rpc("post_bud_call", "user-jwt", {}) == {"ok": True}
    assert seen == [("/rest/v1/rpc/post_bud_call", "Bearer user-jwt")]
    with pytest.raises(CallRefused) as owner_only:
        rpc("create_bud_call", "user-jwt", {})
    assert (owner_only.value.status, owner_only.value.message) == (
        403,
        "Only Ada can call this Bud",
    )
    with pytest.raises(CallRefused) as hidden:
        rpc("bud_call", "user-jwt", {})
    assert hidden.value.status == 502 and "internal" not in hidden.value.message
