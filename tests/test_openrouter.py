import json

import httpx
import pytest
from sqlalchemy import text
from test_access_gateway import client, upstream  # noqa: F401
from test_bud_model import FUNCTIONS, RESPONSE, Recorder, ledger, task  # noqa: F401

from aedrova_site import openrouter as router
from aedrova_site.bud_tasks.model import BudModel
from aedrova_site.config import Config
from aedrova_site.store import Denied

SOL = "openai/gpt-6.2-sol"
ASTRA = "openai/gpt-6.3-astra"
GOOGLE = "google/gemini-4-neon"
APPROVED = {SOL: ["medium", "high"], ASTRA: ["high"], router.HAIKU: [], GOOGLE: ["medium", "high"]}
CSRF = {"x-csrf-token": "csrf-a"}
ARGS = dict(workspace="space-a", request_id="router-request-00001", provider="codex")
PATH = "/gateway/codex/v1/responses"


@pytest.fixture
def app(client):  # noqa: F811
    cfg = client.app.state.config
    cfg.openrouter_enabled = True
    cfg.openrouter_key = "secret-testing"
    cfg.models = {}
    cfg.openrouter_approved = APPROVED
    cfg.validate()
    return client


def run(app, **options):
    resp = app.post("/api/runs", headers=CSRF, json={**ARGS, **options})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_selection_and_revocation(app, monkeypatch):
    catalog = app.get("/api/ai/models/space-a").json()["items"]
    assert len(catalog) == 4
    chosen = next(r["id"] for r in catalog if r["router_id"] == GOOGLE)
    request = run(app, model=chosen, workflow="build", effort="medium")
    headers = {"Authorization": "Bearer " + request["token"]}
    result = {
        "status": "completed",
        "usage": {"input_tokens": 10, "output_tokens": 12, "cost": 0.0000101},
    }
    response = {"type": "response.completed", "response": result}
    calls = upstream(monkeypatch, ("data: " + json.dumps(response) + "\n\n").encode())
    body = {
        "model": "forged",
        "input": "hello",
        "stream": True,
        "tools": FUNCTIONS,
        "provider": {"zdr": False},
        "plugins": [{"id": "web"}],
        "models": [SOL],
        "store": True,
    }
    for _ in range(2):
        resp = app.post(PATH, headers=headers, json=body)
        assert "response.completed" in resp.text, resp.text
    assert len(calls) == 1
    url, kw = calls[0]
    assert url == router.URL
    assert kw["headers"]["Authorization"] == "Bearer secret-testing"
    sent = json.loads(kw["content"])
    assert sent["model"] == GOOGLE and sent["reasoning"] == {"effort": "medium"}
    assert sent["tools"] == FUNCTIONS and sent["store"] is False
    assert sent["provider"]["zdr"] and "models" not in sent and "plugins" not in sent
    with app.app.state.store.tx() as db:
        assert db.scalar(text("select actual from inference")) == 11
    policy = {"providers": ["Google"], "models": []}
    route = "/api/ai/restrictions/space-a"
    app.accounts.role = "member"
    assert app.put(route, headers=CSRF, json=policy).status_code == 403
    app.accounts.role = "owner"
    assert app.put(route, headers=CSRF, json=policy).json() == policy
    assert app.get(route).json()["providers"] == policy["providers"]
    assert app.get("/api/ai/restrictions/space-b").status_code == 403
    assert len(app.get("/api/ai/models/space-a").json()["items"]) == 3
    assert app.post(PATH, headers=headers, json=body).status_code == 403
    assert len(calls) == 1


def test_paid_auto_and_unsupported(app):
    for bad in (
        {"effort": "high"},
        {"model": "or-google.gemini-4-neon", "effort": "xhigh"},
        {"model": "unapproved"},
    ):
        assert app.post("/api/runs", headers=CSRF, json={**ARGS, **bad}).status_code == 403
    access = run(app, model="auto", workflow="build")
    assert access["model"] == "or-openai.gpt-6.3-astra"
    for key, value in (("previous_response_id", "fake"), ("tools", [{"type": "web_search"}])):
        assert (
            app.post(
                PATH,
                headers={"Authorization": "Bearer " + access["token"]},
                json={"input": "test", key: value},
            ).status_code
            == 403
        )


def test_free(app, monkeypatch):
    monkeypatch.setattr(app.app.state.store, "member_plan", lambda *_: "free")
    assert app.get("/api/ai/models/space-a").json() == {"items": [], "auto_only": True}
    assert (
        app.post(
            "/api/runs", headers=CSRF, json={**ARGS, "model": "or-openai.gpt-6.2-sol"}
        ).status_code
        == 403
    )
    assert run(app, model="auto")["model"] == "or-anthropic.claude-haiku-5.5"


@pytest.mark.parametrize("plan,expected", [("monthly", SOL), ("free", router.HAIKU)])
def test_bud_tool_and_settlement(ledger, monkeypatch, plan, expected):  # noqa: F811
    monkeypatch.setattr(ledger, "member_plan", lambda *_: plan)
    cfg = Config(
        openrouter_enabled=True, openrouter_key="secret-testing", openrouter_approved=APPROVED
    )
    recorder = Recorder(body={**RESPONSE, "usage": {**RESPONSE["usage"], "cost": 0.000081}})
    bud = BudModel(cfg, ledger, transport=httpx.MockTransport(recorder))
    result = bud.respond(task(), "Use tools.", [{"role": "user", "content": "test"}], FUNCTIONS)
    assert result["text"] == "Looking into it."
    assert result["spend"]["spent"] == 81
    assert json.loads(recorder.requests[0].content)["model"] == expected
    router.restrict(
        ledger,
        "space",
        {"providers": list({m["vendor"] for m in router.MODELS.values()}), "models": []},
    )
    with pytest.raises(Denied):
        bud.respond(task(), "Use tools.", [], FUNCTIONS)
    assert len(recorder.requests) == 1


def test_config_and_inventory():
    assert len(router.MODELS) == 21
    cfg = Config(
        openrouter_enabled=True,
        openrouter_key="secret-testing",
        openrouter_approved={k: [] for k in router.MODELS},
    )
    cfg.validate()
    assert "secret-testing" not in repr(cfg)
    for bad in ({}, {"bogus": []}, {SOL: ["invalid"]}):
        cfg.openrouter_approved = bad
        with pytest.raises(ValueError):
            cfg.validate()
    for invalid in (None, "NaN", "inf", -1, True):
        assert router.charge({"cost": invalid}) is None


def test_unavailable_auto_changes_only_on_new_selection(app, monkeypatch):
    access = run(app, workflow="build")
    headers = {"Authorization": "Bearer " + access["token"]}
    calls = upstream(monkeypatch, b"", status=503)
    response = app.post(PATH, headers=headers, json={"input": "test"})
    assert "503" in response.text and len(calls) == 1
    cfg = app.app.state.config
    store = app.app.state.store
    auto = router.select(cfg, store, "space-a", "monthly", tier="Flagship")
    assert auto["router_id"] == SOL and auto["fallback_from"] == "GPT-6.3 Astra"
    assert router.select(cfg, store, "space-a", "monthly", access["model"])["router_id"] == ASTRA
    router.unavailable(store, {"router_id": router.HAIKU}, 503)
    with pytest.raises(Denied):
        router.select(cfg, store, "space-a", "free")


def test_synthetic_probe_checks_real_wire_format():
    from scripts.probe_router import probe

    calls = []

    def answer(request):
        wire = json.loads(request.content)
        calls.append(wire)
        assert wire["model"] == SOL and wire["stream"] and not wire["store"]
        if len(calls) == 1:
            output = [
                {
                    "type": "function_call",
                    "name": "build_status",
                    "call_id": "unique",
                    "arguments": "{}",
                }
            ]
        else:
            assert wire["input"][-1]["call_id"] == "unique"
            assert wire["text"]["format"]["strict"]
            output = [
                {
                    "type": "message",
                    "content": [{"type": "output_text", "text": '{"code":"B-7419"}'}],
                }
            ]
        result = {"model": SOL, "output": output, "status": "completed", "usage": {"cost": 0.001}}
        event = {"type": "response.completed", "response": result}
        return httpx.Response(200, text="data: " + json.dumps(event) + "\n\n")

    with httpx.Client(transport=httpx.MockTransport(answer)) as transport_client:
        assert probe(transport_client, "test-key", SOL, "high") == "0.002"
    assert len(calls) == 2


def test_refresh_retires_missing_models_and_never_auto_approves_new_ids(monkeypatch):
    from aedrova_site import router_inventory

    rows = {k: dict(router.MODELS[k]) for k in (SOL, ASTRA)}
    live = {
        "id": SOL,
        "pricing": {"prompt": "0.000003", "completion": "0.00001"},
        "context_length": 65536,
        "top_provider": {"max_completion_tokens": 1024},
        "architecture": {"input_modalities": ["text"]},
        "supported_parameters": rows[SOL]["parameters"],
    }
    response = httpx.Response(
        200,
        json={"data": [live, {**live, "id": "openai/unreviewed"}]},
        request=httpx.Request("GET", "https://example.test"),
    )
    monkeypatch.setattr(router_inventory, "_due", 0)
    monkeypatch.setattr(router_inventory.httpx, "get", lambda *a, **kw: response)
    router_inventory.refresh(rows).join()  # the fetch runs off the request's thread
    assert rows[SOL]["input_rate"] == 3000000
    assert not rows[ASTRA]["available"]
    assert "openai/unreviewed" not in rows


def test_reservation_uses_reachable_rate_tiers():
    row = router.MODELS[SOL]
    threshold = row["pricing"]["overrides"][0]["min_prompt_tokens"]
    assert router.bounded_rates(row, threshold - 1)["output_rate"] == 10_000_000
    assert router.bounded_rates(row, threshold)["output_rate"] == 15_000_000


def test_model_mismatch_is_not_relayed_or_cached(app, monkeypatch):
    access = run(app)
    headers = {"Authorization": "Bearer " + access["token"]}
    upstream(
        monkeypatch,
        b'data: {"type":"response.completed","response":{"model":"other","output":"hidden"}}\n\n',
    )
    response = app.post(PATH, headers=headers, json={"input": "test", "stream": True})
    assert "hidden" not in response.text and "interrupted" in response.text


def test_all_approved_models_get_distinct_portable_profiles(app):
    cfg = app.app.state.config
    cfg.openrouter_approved = {k: [] for k in router.MODELS}
    models = router.profiles(cfg, app.app.state.store, "space-a")
    assert len(models) == 21 and len({r["vendor"] for r in models.values()}) == 10
    for row in models.values():
        payload = router.payload(row, {"input": "test", "tools": FUNCTIONS})
        assert payload["model"] == row["router_id"]
        assert "reasoning" not in payload


def test_route_extensions_are_scoped_and_manual_choice_wins(app, monkeypatch):
    cfg = app.app.state.config
    cfg.openrouter_extensions = {SOL: ["screenshots", "encrypted_reasoning"]}
    router.validate(cfg)
    store = app.app.state.store
    assert (
        router.select(
            cfg, store, "space-a", "monthly", "or-" + ASTRA.replace("/", "."), task_kind="visual"
        )["router_id"]
        == ASTRA
    )
    selected = run(app, model="auto", workflow="build", task_kind="visual")
    assert selected["model"] == "or-" + SOL.replace("/", ".")
    assert selected["model_capabilities"]["screenshots"]
    headers = {"Authorization": "Bearer " + selected["token"]}
    calls = upstream(monkeypatch, b"", status=503)
    for value in ["https://example.com/test.png", "data:image/png;base64,invalid"]:
        image = {"type": "input_image", "image_url": value}
        assert app.post(PATH, headers=headers, json={"input": [image]}).status_code == 403
    assert not calls
    png = (
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAA"
        "AC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRZkAAAAASUVORK5CYII="
    )
    image = {"type": "input_image", "image_url": "data:image/png;base64," + png}
    response = app.post(
        PATH, headers=headers, json={"input": [{"role": "user", "content": [image]}]}
    )
    assert calls, response.text
    sent = json.loads(calls[0][1]["content"])
    assert sent["include"] == ["reasoning.encrypted_content"]
    assert sent["input"][0]["content"][0] == image


def test_auto_reports_unavailable_tier(app):
    cfg = app.app.state.config
    cfg.openrouter_approved = {SOL: ["high"]}
    chosen = router.select(cfg, app.app.state.store, "space-a", "monthly", tier="Flagship")
    assert chosen["fallback_from"] == "Flagship tier"


@pytest.mark.parametrize(
    "role", ["Builder", "Designer", "Finance", "Marketer", "Product", "Researcher"]
)
def test_complex_bud_work_uses_flagship(ledger, monkeypatch, role):  # noqa: F811
    monkeypatch.setattr(ledger, "member_plan", lambda *_: "monthly")
    cfg = Config(
        openrouter_enabled=True, openrouter_key="secret-testing", openrouter_approved=APPROVED
    )
    recorder = Recorder(body={**RESPONSE, "usage": {**RESPONSE["usage"], "cost": 0.000081}})
    model = BudModel(cfg, ledger, transport=httpx.MockTransport(recorder))
    model.respond(
        dict(task(), role=role, request="Review conflicting launch requirements"),
        "Use tools.",
        [],
        FUNCTIONS,
    )
    assert json.loads(recorder.requests[0].content)["model"] == ASTRA


def test_auto_builds_never_default_to_extra_high(app):
    cfg = app.app.state.config
    cfg.openrouter_approved = {
        SOL: ["low", "medium", "high", "xhigh"],
        ASTRA: ["low", "medium"],
        router.HAIKU: ["xhigh"],
        GOOGLE: [],
    }
    profiles = router.profiles(cfg, app.app.state.store, "space-a")
    models = {r["router_id"]: r for r in profiles.values()}
    assert models[SOL]["build_reasoning_effort"] == "high"
    assert models[SOL]["reasoning_efforts"] == ["low", "medium", "high", "xhigh"]
    assert models[ASTRA]["build_reasoning_effort"] == "medium"
    assert models[router.HAIKU]["build_reasoning_effort"] == "xhigh"
    assert "build_reasoning_effort" not in models[GOOGLE]


def test_auto_reply_effort_follows_the_kind_of_reply():
    model = {
        "reasoning_efforts": ["low", "medium", "high", "xhigh"],
        "build_reasoning_effort": "high",
    }
    effort = router.run_effort
    # Reasoning comes before the first word: a plain reply should not think at High.
    assert effort(model, {"task_kind": "general"}) == "low"
    assert effort(model, {}) == "low"
    assert effort(model, {"task_kind": "context"}) == "medium"
    assert effort(model, {"task_kind": "research"}) == "medium"
    # Builds and other agent work keep the build effort.
    assert effort(model, {"workflow": "build", "task_kind": "general"}) == "high"
    assert effort(model, {"task_kind": "engineering"}) == "high"
    # A person's own pick always applies.
    assert effort(model, {"task_kind": "general", "effort": "xhigh"}) == "xhigh"
    # A request may ask for less (the step checklist, choosing Bud tools), never for more.
    assert effort(model, {"workflow": "build"}, "low") == "low"
    assert effort(model, {"task_kind": "general"}, "xhigh") == "low"
    assert effort(model, {"task_kind": "context", "effort": "high"}, "low") == "low"
    assert effort(model, {"task_kind": "context"}, "max") == "medium"
    assert effort(model, {"task_kind": "context"}, {"effort": "low"}) == "medium"


def test_auto_reply_effort_uses_only_approved_levels():
    assert router.run_effort({"reasoning_efforts": ["high", "xhigh"]}, {}) == "high"
    assert (
        router.run_effort({"reasoning_efforts": ["low", "high"]}, {"task_kind": "context"}) == "low"
    )
    assert router.run_effort({"reasoning_efforts": []}, {}) is None
    assert router.run_effort({}, {"workflow": "build"}) is None


def test_context_replies_use_the_balanced_tier(app):
    context = run(app, model="auto", task_kind="context")
    app.post(f"/api/runs/{context['id']}/close", headers=CSRF)
    research = run(app, model="auto", task_kind="research", request_id="research-request-0001")
    assert context["model_capabilities"]["task_kind"] == "context"
    assert not context["model_capabilities"]["quality_reply"]
    assert research["model_capabilities"]["quality_reply"]


def test_auto_reply_and_checklist_effort_reach_the_provider(app, monkeypatch):
    result = {"status": "completed", "usage": {"input_tokens": 1, "output_tokens": 1, "cost": 0}}
    event = {"type": "response.completed", "response": result}
    calls = upstream(monkeypatch, ("data: " + json.dumps(event) + "\n\n").encode())

    def sent(access, **extra):
        headers = {"Authorization": "Bearer " + access["token"]}
        body = {"input": "hello " + str(len(calls)), "stream": True, **extra}
        assert "response.completed" in app.post(PATH, headers=headers, json=body).text
        return json.loads(calls[-1][1]["content"]).get("reasoning")

    reply = run(app, model="auto")
    # The Balanced route here approves medium and high; a plain reply takes the lightest.
    assert sent(reply) == {"effort": "medium"}
    assert sent(reply, reasoning={"effort": "high"}) == {"effort": "medium"}
    app.post(f"/api/runs/{reply['id']}/close", headers=CSRF)
    build = run(app, model="auto", workflow="build", request_id="build-request-000001")
    assert sent(build) == {"effort": "high"}
    # Only approved levels exist: this route approves High alone, so nothing goes lower.
    assert sent(build, reasoning={"effort": "medium"}) == {"effort": "high"}
    app.post(f"/api/runs/{build['id']}/close", headers=CSRF)
    picked = run(
        app,
        model="or-" + SOL.replace("/", "."),
        workflow="build",
        effort="high",
        request_id="picked-request-00001",
    )
    assert sent(picked) == {"effort": "high"}
    # The step checklist asks for less on the build's own run, and gets it.
    assert sent(picked, reasoning={"effort": "medium"}) == {"effort": "medium"}
