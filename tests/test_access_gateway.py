"""Fresh workspace authorization, CSRF/PKCE boundaries and billable failure accounting."""

import json
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from aedrova_site.app import create_app
from aedrova_site.config import Config
from aedrova_site.gateway import cost
from aedrova_site.policy import LEGACY_PLAN_POLICY as PLAN_POLICY
from aedrova_site.store import Denied

MODELS = {
    "codex": {
        "id": "gpt-5.3-codex",
        "input_rate": 1_750_000,
        "output_rate": 14_000_000,
        "cache_read_rate": 175_000,
    },
    "claude_code": {
        "id": "claude-sonnet-5-5",
        "input_rate": 2_000_000,
        "output_rate": 10_000_000,
        "cache_read_rate": 200_000,
        "cache_write_rate": 2_500_000,
        "cache_long_write_rate": 4_000_000,
    },
}


class Accounts:
    revoked = False
    role = "owner"

    def user(self, token):
        if token != "access-a":
            raise Denied("Sign in again.")
        return {"id": "user-a"}

    def require(self, token, workspace, *, billing=False):
        user = self.user(token)
        if self.revoked or workspace != "space-a" or (billing and self.role != "owner"):
            raise Denied("Workspace access denied.")
        return user


@pytest.fixture
def client(tmp_path):
    app = create_app(
        Config(
            database=f"sqlite:///{tmp_path / 'app.sqlite'}",
            gateway_enabled=True,
            models=MODELS,
            openai_key="server-only-key",
            anthropic_key="server-only-claude",
        )
    )
    identity = Accounts()
    app.state.identity.user = identity.user
    app.state.identity.require = identity.require
    store = app.state.store
    store.customer("space-a", "cus_a")
    store.subscription(
        "evt",
        "cus_a",
        "sub_a",
        "monthly",
        "active",
        100,
        int(time.time()) + 1000,
        PLAN_POLICY["monthly"],
    )
    store.session("web-session", {"access_token": "access-a", "csrf": "csrf-a"})
    with TestClient(app) as value:
        value.cookies.set("aedrova_session", "web-session")
        value.accounts = identity
        yield value
    store.engine.dispose()


def begin(client, provider="codex"):
    response = client.post(
        "/api/runs",
        headers={"x-csrf-token": "csrf-a"},
        json={"workspace": "space-a", "provider": provider, "request_id": "build-request-00001"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_coding_build_access_stays_valid_past_reply_limit(client):
    from sqlalchemy import text

    before = int(time.time())
    response = client.post(
        "/api/runs",
        headers={"x-csrf-token": "csrf-a"},
        json={
            "workspace": "space-a",
            "provider": "codex",
            "request_id": "long-build-request-01",
            "workflow": "build",
        },
    )
    assert response.status_code == 200
    run = response.json()
    assert run["limits"]["run_seconds"] == 45 * 60
    assert run["expires"] >= before + 45 * 60
    store = client.app.state.store
    with store.engine.connect() as db:
        expires = db.execute(
            text("SELECT expires FROM runs WHERE id=:id"), {"id": run["id"]}
        ).scalar_one()
    assert expires == run["expires"]
    assert store.run(run["token"])["id"] == run["id"]


@pytest.mark.parametrize(
    "path,body",
    [
        (
            "/api/runs",
            {"workspace": "space-a", "provider": "codex", "request_id": "build-request-00001"},
        ),
        (
            "/api/checkout",
            {"workspace": "space-a", "plan": "monthly", "request_id": "checkout-request-01"},
        ),
        ("/api/portal/space-a", {}),
        ("/api/logout", {}),
    ],
)
def test_cookie_mutations_require_csrf(client, path, body):
    assert client.post(path, json=body).status_code == 403


def test_foreign_workspace_and_member_billing_denied_before_stripe(client, monkeypatch):
    monkeypatch.setattr("stripe.checkout.Session.create", lambda **kw: pytest.fail("No checkout"))
    assert client.get("/api/balance/space-b").status_code == 403
    client.accounts.role = "member"
    assert (
        client.post(
            "/api/checkout",
            headers={"x-csrf-token": "csrf-a"},
            json={"workspace": "space-a", "plan": "monthly", "request_id": "checkout-request-01"},
        ).status_code
        == 403
    )


def test_desktop_bearer_works_without_browser_csrf_and_no_shared_key_exposed(client):
    client.cookies.clear()
    response = client.post(
        "/api/runs",
        headers={"Authorization": "Bearer access-a"},
        json={"workspace": "space-a", "provider": "codex", "request_id": "desktop-request-01"},
    )
    assert response.status_code == 200
    assert "server-only" not in response.text and "access-a" not in response.text
    assert response.json()["base_url"] == "http://127.0.0.1:8090/gateway/codex/v1"


def test_inference_rechecks_revocation_and_provider_binding(client):
    access = begin(client)
    headers = {"Authorization": "Bearer " + access["token"]}
    assert (
        client.post("/gateway/claude_code/v1/messages", headers=headers, json={}).status_code == 403
    )
    client.accounts.revoked = True
    assert client.post("/gateway/codex/v1/responses", headers=headers, json={}).status_code == 403
    assert client.app.state.store.balance("space-a")["reserved"] == 0


def test_waitlist_ai_pilot_only_funds_and_runs_in_the_configured_workspace(tmp_path):
    from pathlib import Path

    claude = json.loads((Path(__file__).parents[1] / "config/models.anthropic.json").read_text())
    pilot = "dfa20ae0-0352-42c3-8c4e-ab81291b4150"
    sibling = "9ab7ac73-a594-4bff-9ad6-977d7758ee93"
    config = Config(
        database=f"sqlite:///{tmp_path / 'pilot.sqlite'}",
        waitlist_only=True,
        gateway_enabled=True,
        ai_pilot_workspace=pilot,
        models={"codex": MODELS["codex"], **claude},
        openai_key="server-only-key",
        anthropic_key="server-only-claude",
    )
    config.validate()
    app = create_app(config)
    identity = app.state.identity
    identity.require = lambda *_args, **_kwargs: {"id": "pilot-owner"}
    headers = {"Authorization": "Bearer access-a"}

    def start(client, workspace, request_id):
        return client.post(
            "/api/runs",
            headers=headers,
            json={"workspace": workspace, "provider": "codex", "request_id": request_id},
        )

    with TestClient(app) as client:
        assert client.get("/download", follow_redirects=False).headers["location"] == "/waitlist"
        assert client.post(f"/api/free/{sibling}", headers=headers).status_code == 403
        assert start(client, sibling, "pilot-denied-attempt").status_code == 403
        assert client.post(f"/api/free/{pilot}", headers=headers).status_code == 200
        root_pilot = identity.billing_context
        identity.billing_context = lambda *_args, **_kwargs: {"billing_workspace": sibling}
        assert start(client, pilot, "pilot-inherited-attempt").status_code == 403
        identity.billing_context = root_pilot
        run = start(client, pilot, "pilot-allowed-attempt")
        assert run.status_code == 200
        assert run.json()["model"] == "claude-haiku-5-5"
        assert run.json()["provider"] == "claude_code"
        config.ai_pilot_workspace = sibling
        assert (
            client.post(
                "/gateway/claude_code/v1/messages",
                headers={"Authorization": "Bearer " + run.json()["token"]},
                json={},
            ).status_code
            == 403
        )
        assert app.state.store.balance(pilot)["reserved"] == 0


@pytest.mark.parametrize(
    "body",
    [
        [],
        {"tools": ["bad"]},
        {"tools": [{"type": "code_interpreter"}]},
        {"tools": [{"type": "web_search_preview"}]},
        {"input": [{"type": "input_image", "image_url": "https://example.invalid"}]},
        {"previous_response_id": "resp_external"},
        {"background": True},
        {"max_output_tokens": "invalid"},
    ],
)
def test_unbounded_or_invalid_requests_rejected_before_reservation(client, body):
    access = begin(client)
    response = client.post(
        "/gateway/codex/v1/responses",
        json=body,
        headers={"Authorization": "Bearer " + access["token"]},
    )
    assert response.status_code == 403
    assert client.app.state.store.balance("space-a")["reserved"] == 0


@pytest.mark.parametrize(
    "option", [{"inference_geo": "us"}, {"speed": "fast"}, {"inference_geo": None}]
)
def test_claude_cannot_request_unpriced_premium_modes(client, monkeypatch, option):
    access = begin(client, "claude_code")
    requests = upstream(monkeypatch, b"")
    response = client.post(
        "/gateway/claude_code/v1/messages",
        json={"messages": [{"role": "user", "content": "hello"}], **option},
        headers={"x-api-key": access["token"]},
    )
    assert response.status_code == 403
    assert not requests
    balance = client.app.state.store.balance("space-a")
    assert balance["reserved"] == balance["spent"] == 0


def test_configured_sonnet_cache_usage_matches_verified_standard_rates():
    from pathlib import Path

    model = json.loads(
        (Path(__file__).parents[1] / "config" / "models.anthropic.json").read_text()
    )["claude_code"]
    assert (
        cost({"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 1_000_000}, model)
        == 100_000
    )
    assert (
        cost(
            {"input_tokens": 0, "output_tokens": 0, "cache_creation_input_tokens": 1_000_000},
            model,
        )
        == 2_500_000
    )
    assert (
        cost(
            {
                "input_tokens": 0,
                "output_tokens": 0,
                "cache_creation_input_tokens": 1_000_000,
                "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000},
            },
            model,
        )
        == 4_000_000
    )


def upstream(monkeypatch, data, *, status=200, fail=False):
    requests = []

    class Stream:
        status_code = status

        async def __aenter__(self):
            if fail:
                raise httpx.ConnectError("private diagnostic")
            return self

        async def __aexit__(self, *a):
            pass

        async def aiter_bytes(self):
            yield data

    class Provider:
        def __init__(self, **kw):
            assert not kw["follow_redirects"]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        def stream(self, method, url, **kw):
            requests.append((url, kw))
            return Stream()

    monkeypatch.setattr("aedrova_site.gateway.httpx.AsyncClient", Provider)
    return requests


def test_successful_stream_charged_once_replayed_and_server_controls_model(client, monkeypatch):
    access = begin(client)
    data = (
        b"data: "
        b'{"type":"response.completed","response":{"usage":{"inpu'
        b't_tokens":100,"output_tokens":10}}}\n\n'
    )
    requests = upstream(monkeypatch, data)
    body = {"model": "expensive-unapproved-model", "stream": True, "input": "hello"}
    headers = {"Authorization": "Bearer " + access["token"]}
    first = client.post("/gateway/codex/v1/responses", json=body, headers=headers)
    assert first.content == data
    assert client.post("/gateway/codex/v1/responses", json=body, headers=headers).content == data
    assert len(requests) == 1
    forwarded = json.loads(requests[0][1]["content"])
    assert forwarded["model"] == MODELS["codex"]["id"]
    assert forwarded["store"] is False and forwarded["service_tier"] == "default"
    assert requests[0][0] == "https://api.openai.com/v1/responses"
    assert client.app.state.store.balance("space-a")["spent"] == 315
    assert client.app.state.store.balance("space-a")["reserved"] == 0


@pytest.mark.parametrize("failure", ["rejected", "connection", "incomplete"])
def test_provider_failures_have_no_silent_replay_or_secret_diagnostics(
    client, monkeypatch, failure
):
    access = begin(client)
    requests = upstream(
        monkeypatch,
        b'data: {"type":"response.created"}\n\n',
        status=401 if failure == "rejected" else 200,
        fail=failure == "connection",
    )
    body = {"stream": True, "input": "hello"}
    headers = {"Authorization": "Bearer " + access["token"]}
    response = client.post("/gateway/codex/v1/responses", json=body, headers=headers)
    assert "private diagnostic" not in response.text and "server-only-key" not in response.text
    assert client.post("/gateway/codex/v1/responses", json=body, headers=headers).status_code == 403
    assert len(requests) == 1
    balance = client.app.state.store.balance("space-a")
    assert balance["reserved"] == 0
    assert balance["spent"] == 0 if failure == "rejected" else balance["spent"] > 0


def test_claude_count_requires_fresh_membership_and_does_not_spend(client):
    access = begin(client, "claude_code")
    headers = {"x-api-key": access["token"]}
    assert (
        client.post(
            "/gateway/claude_code/v1/messages/count_tokens", headers=headers, json={}
        ).status_code
        == 200
    )
    client.accounts.revoked = True
    assert (
        client.post(
            "/gateway/claude_code/v1/messages/count_tokens", headers=headers, json={}
        ).status_code
        == 403
    )
    assert client.app.state.store.balance("space-a")["spent"] == 0


def test_cost_accounts_for_provider_specific_caches():
    assert (
        cost(
            {
                "input_tokens": 100,
                "input_tokens_details": {"cached_tokens": 80},
                "output_tokens": 10,
            },
            MODELS["codex"],
        )
        == 189
    )
    assert (
        cost(
            {
                "input_tokens": 100,
                "output_tokens": 10,
                "cache_read_input_tokens": 100,
                "cache_creation_input_tokens": 200,
                "cache_creation": {"ephemeral_1h_input_tokens": 100},
            },
            MODELS["claude_code"],
        )
        == 970
    )
    assert cost({"input_tokens": 1, "output_tokens": -1}, MODELS["codex"]) is None


def test_oauth_pkce_one_use_and_error_redirect(client, monkeypatch):
    from urllib.parse import parse_qs, urlsplit

    response = client.get("/auth/google", follow_redirects=False)
    assert (
        response.status_code == 303 and "code_challenge_method=s256" in response.headers["location"]
    )
    assert (
        "HttpOnly" in response.headers["set-cookie"]
        and "SameSite=lax" in response.headers["set-cookie"]
    )
    query = parse_qs(urlsplit(response.headers["location"]).query)
    assert query["scopes"] == ["openid email profile"]
    monkeypatch.setattr(
        client.app.state.identity, "request", lambda *a, **kw: {"access_token": "access-a"}
    )
    callback = client.get("/auth/callback?code=one-use", follow_redirects=False)
    assert callback.status_code == 303 and callback.headers["location"] == "/account"
    assert (
        client.get("/auth/callback?code=one-use", follow_redirects=False).headers["location"]
        == "/account?login_error=1"
    )


def test_wrong_origin_and_logout_session_revocation(client):
    assert (
        client.post(
            "/api/logout", headers={"Origin": "https://foreign.invalid", "x-csrf-token": "csrf-a"}
        ).status_code
        == 403
    )
    assert client.post("/api/logout", headers={"x-csrf-token": "csrf-a"}).status_code == 200
    assert client.get("/api/session").status_code == 403


def test_compaction_is_metered_and_preserves_stateless_budget_boundary(client, monkeypatch):
    access = begin(client)
    data = json.dumps(
        {
            "object": "response.compaction",
            "usage": {"input_tokens": 100, "output_tokens": 10},
            "output": [],
        }
    ).encode()
    requests = upstream(monkeypatch, data)
    response = client.post(
        "/gateway/codex/v1/responses/compact",
        json={"input": "hello"},
        headers={"Authorization": "Bearer " + access["token"]},
    )
    assert response.content == data
    assert requests[0][0].endswith("/responses/compact")
    assert "max_output_tokens" not in json.loads(requests[0][1]["content"])
    assert client.app.state.store.balance("space-a")["spent"] == 315


def test_claude_stream_with_caching_charges_actual_usage(client, monkeypatch):
    access = begin(client, "claude_code")
    data = (
        b"data: "
        b'{"type":"message_start","message":{"usage":{"input_toke'
        b'ns":100,"output_tokens":0,"cache_read_input_tokens":100'
        b"}}}\n\ndata: "
        b'{"type":"message_delta","usage":{"output_tokens":10}}\n\n'
        b'data: {"type":"message_stop"}\n\n'
    )
    requests = upstream(monkeypatch, data)
    response = client.post(
        "/gateway/claude_code/v1/messages",
        json={
            "stream": True,
            "messages": [{"role": "user", "content": "hello"}],
            "max_tokens": 100,
        },
        headers={"x-api-key": access["token"]},
    )
    assert response.content == data
    assert client.app.state.store.balance("space-a")["spent"] == 320
    assert requests[0][0] == "https://api.anthropic.com/v1/messages"
    assert json.loads(requests[0][1]["content"])["service_tier"] == "standard_only"


def test_workspace_creation_transfers_nickname_through_existing_onboarding_rpc(client, monkeypatch):
    calls = []
    monkeypatch.setattr(
        client.app.state.identity,
        "request",
        lambda path, token, **kw: calls.append((path, kw)) or "space-new",
    )
    response = client.post(
        "/api/workspaces",
        json={"name": "New team", "nickname": "Atlas"},
        headers={"x-csrf-token": "csrf-a"},
    )
    assert response.status_code == 200 and response.json()["id"] == "space-new"
    assert calls[0][0] == "/rest/v1/rpc/onboard_workspace"
    assert calls[0][1]["data"] == {
        "p_name": "New team",
        "p_nickname": "Atlas",
        "p_provider": "codex",
    }


def test_total_deadline_stops_trickling_provider_and_keeps_uncertain_accounting(
    client, monkeypatch
):
    import asyncio

    access = begin(client)
    client.app.state.config.provider_deadline_seconds = 0.01

    class Stream:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        async def aiter_bytes(self):
            await asyncio.sleep(0.04)
            yield b"private-provider-output"

    class Provider:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            pass

        def stream(self, *a, **kw):
            return Stream()

    monkeypatch.setattr("aedrova_site.gateway.httpx.AsyncClient", Provider)
    result = client.post(
        "/gateway/codex/v1/responses",
        json={"stream": True, "input": "test"},
        headers={"Authorization": "Bearer " + access["token"]},
    )
    assert "interrupted" in result.text and "private-provider-output" not in result.text
    balance = client.app.state.store.balance("space-a")
    assert balance["reserved"] == 0 and balance["spent"] > 0


@pytest.mark.parametrize("complete", [False, True])
def test_closing_stream_settles_available_usage(client, monkeypatch, complete):
    import asyncio
    from types import SimpleNamespace

    from aedrova_site.gateway import inference

    access = begin(client)
    frame = (
        b'data: {"type":"response.completed","response":'
        b'{"usage":{"input_tokens":100,"output_tokens":10}}}\n\n'
        if complete
        else b'data: {"type":"response.created"}\n\n'
    )
    upstream(monkeypatch, frame)

    async def body():
        return b'{"stream":true,"input":"test"}'

    async def disconnected():
        return False

    request = SimpleNamespace(
        headers={"authorization": "Bearer " + access["token"]},
        body=body,
        is_disconnected=disconnected,
    )

    async def close_after_first_chunk():
        response = await inference(
            request,
            "codex",
            client.app.state.config,
            client.app.state.store,
            client.app.state.identity,
        )
        assert await anext(response.body_iterator)
        await response.body_iterator.aclose()

    asyncio.run(close_after_first_chunk())
    balance = client.app.state.store.balance("space-a")
    assert balance["reserved"] == 0
    assert balance["spent"] == 315 if complete else balance["spent"] > 315


@pytest.mark.parametrize(
    "data", [b"data: []\n\n", b'data: {"type":"response.completed","response":null}\n\n']
)
def test_malformed_provider_metadata_fails_without_exposing_diagnostics(client, monkeypatch, data):
    access = begin(client)
    upstream(monkeypatch, data)
    result = client.post(
        "/gateway/codex/v1/responses",
        json={"stream": True, "input": "test"},
        headers={"Authorization": "Bearer " + access["token"]},
    )
    assert "interrupted" in result.text
    assert client.app.state.store.balance("space-a")["reserved"] == 0


@pytest.mark.parametrize("provider", ["codex", "claude_code"])
@pytest.mark.parametrize(
    "count,allowed", [(1000, True), (500000, False), (True, False), (-1, False), (None, False)]
)
def test_large_harness_uses_provider_count_before_reservation(
    client, monkeypatch, provider, count, allowed
):
    access = begin(client, provider)
    calls = []

    class Stream:
        status_code = 200

        def __init__(self, counting):
            self.counting = counting

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def aiter_bytes(self):
            yield json.dumps(
                {"input_tokens": count}
                if self.counting
                else {"usage": {"input_tokens": 1000, "output_tokens": 1}}
            ).encode()

    class Provider:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def stream(self, method, url, **kwargs):
            calls.append((url, json.loads(kwargs["content"])))
            return Stream(url.endswith(("input_tokens", "count_tokens")))

    monkeypatch.setattr("aedrova_site.gateway.httpx.AsyncClient", Provider)
    body = (
        {"input": "7" * 200000}
        if provider == "codex"
        else {"messages": [{"role": "user", "content": "7" * 200000}]}
    )
    path = (
        "/gateway/codex/v1/responses" if provider == "codex" else "/gateway/claude_code/v1/messages"
    )
    response = client.post(path, json=body, headers={"Authorization": "Bearer " + access["token"]})
    assert response.status_code == (200 if allowed else 403), response.text
    assert len(calls) == (2 if allowed else 1)
    assert calls[0][1]["model"] == MODELS[provider]["id"]
    assert "max_tokens" not in calls[0][1] and "max_output_tokens" not in calls[0][1]
    assert client.app.state.store.balance("space-a")["reserved"] == 0
    if not allowed:
        assert client.app.state.store.balance("space-a")["spent"] == 0


@pytest.mark.parametrize("mode", ["rejected", "connection", "oversized", "json"])
def test_count_failure_never_starts_generation(client, monkeypatch, mode):
    access = begin(client)
    data = b"x" * 4097 if mode == "oversized" else b"not-json"
    calls = upstream(
        monkeypatch, data, status=429 if mode == "rejected" else 200, fail=mode == "connection"
    )
    response = client.post(
        "/gateway/codex/v1/responses",
        json={"input": "7" * 200000},
        headers={"Authorization": "Bearer " + access["token"]},
    )
    assert response.status_code == 403
    assert len(calls) == 1 and calls[0][0].endswith("/input_tokens")
    assert "private diagnostic" not in response.text
    balance = client.app.state.store.balance("space-a")
    assert balance["reserved"] == balance["spent"] == 0


@pytest.mark.parametrize("provider", ["codex", "claude_code"])
def test_tool_schema_type_property_is_data_not_a_media_tag(client, monkeypatch, provider):
    access = begin(client, provider)
    tool = {
        "name": "lookup",
        "description": "Synthetic typed record",
        "input_schema": {"type": "object", "properties": {"type": {"type": ["string", "null"]}}},
    }
    body = {"messages": [{"role": "user", "content": "Hello"}], "tools": [tool]}
    path = "/gateway/claude_code/v1/messages"
    if provider == "codex":
        tool = {"type": "function", "name": "lookup", "parameters": tool["input_schema"]}
        body = {"input": "Hello", "tools": [tool]}
        path = "/gateway/codex/v1/responses"
    calls = upstream(
        monkeypatch, b'{"status":"completed","usage":{"input_tokens":100,"output_tokens":1}}'
    )
    response = client.post(path, json=body, headers={"Authorization": "Bearer " + access["token"]})
    assert response.status_code == 200
    assert len(calls) == 1
    forwarded = json.loads(calls[0][1]["content"])
    assert forwarded["tools"] == [tool]


@pytest.mark.parametrize("provider", ["codex", "claude_code"])
@pytest.mark.parametrize("invalid_type", [{}, []])
def test_malformed_top_level_tool_type_fails_before_provider(
    client, monkeypatch, provider, invalid_type
):
    access = begin(client, provider)
    calls = upstream(monkeypatch, b"")
    path = (
        "/gateway/codex/v1/responses" if provider == "codex" else "/gateway/claude_code/v1/messages"
    )
    response = client.post(
        path,
        json={"tools": [{"type": invalid_type}]},
        headers={"Authorization": "Bearer " + access["token"]},
    )
    assert response.status_code == 403 and not calls


def test_hosted_web_search_is_capped_reserved_and_charged_per_search(client, monkeypatch):
    access = begin(client)
    data = (
        b'data: {"type":"response.output_item.done","item":{"type":"web_search_call"}}\n\n'
        b"data: "
        b'{"type":"response.completed","response":{"usage":{"inpu'
        b't_tokens":100,"output_tokens":10}}}\n\n'
    )
    requests = upstream(monkeypatch, data)
    body = {
        "stream": True,
        "input": "latest release notes",
        "max_tool_calls": 500,
        "tools": [{"type": "web_search", "search_context_size": "high", "x": 1}],
    }
    headers = {"Authorization": "Bearer " + access["token"]}
    response = client.post("/gateway/codex/v1/responses", json=body, headers=headers)
    assert response.status_code == 200
    forwarded = json.loads(requests[0][1]["content"])
    assert forwarded["tools"] == [{"type": "web_search", "search_context_size": "low"}]
    assert forwarded["max_tool_calls"] == 5
    assert client.app.state.store.balance("space-a")["spent"] == 315 + 10_000
    assert client.app.state.store.balance("space-a")["reserved"] == 0


@pytest.mark.parametrize(
    "provider, selection, kind, expected",
    [
        ("codex", "auto", "general", "gpt-6.2-sol"),
        ("codex", "auto", "research", "gpt-6.3-astra"),
        ("codex", "gpt-6.2-astra", "research", "gpt-6.2-astra"),
        ("claude_code", "claude-opus-5-5", "general", "claude-opus-5-5"),
    ],
)
def test_composer_selection_pins_gateway_model(
    client, monkeypatch, provider, selection, kind, expected
):
    from pathlib import Path

    root = Path(__file__).parents[1]
    monkeypatch.setenv("AEDROVA_MODELS_FILE", str(root / "config/models.beta.json"))
    profiles = Config.load().models
    monkeypatch.setattr(client.app.state.config, "models", profiles)
    catalog = client.get("/api/ai/models/space-a").json()["items"]
    assert {row["id"] for row in catalog} >= {expected, "gpt-6.2-sol", "claude-sonnet-5-5"}
    access = client.post(
        "/api/runs",
        headers={"x-csrf-token": "csrf-a"},
        json={
            "workspace": "space-a",
            "provider": provider,
            "request_id": "model-picker-test-01",
            "workflow": "build",
            "model": selection,
            "task_kind": kind,
        },
    )
    assert access.status_code == 200, access.text
    run = access.json()
    assert run["model"] == expected
    requests = upstream(
        monkeypatch,
        b'{"object":"response","status":"completed","usage":{"input_tokens":10,"output_tokens":10}}',
    )
    endpoint = f"/gateway/{provider}/v1/" + ("responses" if provider == "codex" else "messages")
    body = (
        {"model": "unapproved-override", "input": "test"}
        if provider == "codex"
        else {
            "model": "unapproved-override",
            "messages": [{"role": "user", "content": "test"}],
        }
    )
    response = client.post(endpoint, json=body, headers={"Authorization": "Bearer " + run["token"]})
    assert response.status_code == 200, response.text
    forwarded = json.loads(requests[0][1]["content"])
    assert forwarded["model"] == expected
    if provider == "codex":
        assert run["model_capabilities"]["build_reasoning_effort"] == "max"
        assert forwarded["reasoning"] == {"effort": "max"}
        assert forwarded["store"] is False
    else:
        assert forwarded["output_config"]["effort"] == "max"
        assert forwarded["thinking"] == {"type": "adaptive"}


def test_openai_cache_writes_are_included_in_input_tokens():
    model = {
        "input_rate": 2_000_000,
        "output_rate": 10_000_000,
        "cache_read_rate": 100_000,
        "cache_write_rate": 2_500_000,
        "cache_long_write_rate": 5_000_000,
    }
    assert (
        cost(
            {
                "input_tokens": 100,
                "output_tokens": 2,
                "input_tokens_details": {"cached_tokens": 30, "cache_write_tokens": 40},
            },
            model,
        )
        == 183
    )


def test_free_catalog_and_run_ignore_client_provider_and_reject_model_override(client, monkeypatch):
    from pathlib import Path

    root = Path(__file__).parents[1]
    monkeypatch.setenv("AEDROVA_MODELS_FILE", str(root / "config/models.beta.json"))
    config = client.app.state.config
    monkeypatch.setattr(config, "models", Config.load().models)
    store = client.app.state.store
    with store.tx() as db:
        from sqlalchemy import text

        db.execute(text("UPDATE billing SET plan='free', budget_owner='user-a'"))
    assert client.get("/api/ai/models/space-a").json() == {"items": [], "auto_only": True}
    body = {"workspace": "space-a", "provider": "codex", "request_id": "free-model-pick-01"}
    csrf = {"x-csrf-token": "csrf-a"}
    assert (
        client.post("/api/runs", headers=csrf, json={**body, "model": "gpt-6.2-sol"}).status_code
        == 403
    )
    active = client.post("/api/runs", headers=csrf, json={**body, "model": "auto"}).json()
    assert active["provider"] == "claude_code" and active["model"] == "claude-haiku-5-5"
    auth = {"Authorization": "Bearer " + active["token"]}
    assert client.post("/gateway/codex/v1/responses", headers=auth, json={}).status_code == 403
    requests = upstream(monkeypatch, b'{"usage":{"input_tokens":100,"output_tokens":20}}')
    result = client.post(
        "/gateway/claude_code/v1/messages",
        headers=auth,
        json={
            "model": "claude-fable-5-2",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert result.status_code == 200, result.text
    assert json.loads(requests[0][1]["content"])["model"] == "claude-haiku-5-5"
