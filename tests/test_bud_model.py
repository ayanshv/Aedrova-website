"""Bud model client: provider switch and gateway-equal accounting. No real model is contacted."""

import json
import math
import time

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text

from aedrova_site import request_size
from aedrova_site.bud_tasks.model import BudModel, TaskLimit
from aedrova_site.config import Config
from aedrova_site.gateway import cost
from aedrova_site.store import Denied, Store
from aedrova_site.store_errors import BudgetExhausted, ShortOfBudget

MODEL = {
    "id": "gpt-5.3-codex",
    "input_rate": 1_750_000,
    "output_rate": 14_000_000,
    "cache_read_rate": 175_000,
    "max_input_tokens": 200_000,
}
OPENAI_SECRET = "sk-fixture-openai-not-real"
AZURE_SECRET = "azure-fixture-key-not-real"
USAGE = {
    "input_tokens": 1200,
    "input_tokens_details": {"cached_tokens": 200},
    "output_tokens": 300,
}
FUNCTIONS = [
    {
        "type": "function",
        "name": "record_finding",
        "description": "Save a finding.",
        "parameters": {
            "type": "object",
            "properties": {"summary": {"type": "string"}},
            "required": ["summary"],
        },
    }
]
RESPONSE = {
    "id": "resp_fixture",
    "object": "response",
    "status": "completed",
    "output": [
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Looking into it."}],
        },
        {
            "type": "function_call",
            "call_id": "call_1",
            "name": "record_finding",
            "arguments": '{"summary":"done"}',
        },
    ],
    "usage": USAGE,
}


@pytest.fixture
def ledger(tmp_path, monkeypatch):
    store = Store(
        f"sqlite:///{tmp_path / 'model.sqlite'}",
        Fernet.generate_key().decode(),
        free_enabled=True,
    )
    store.activate_free("owner", "space")
    # Test the paid provider adapter against small ledger limits. Free routing has its own tests.
    monkeypatch.setattr(store, "member_plan", lambda *_: "monthly")
    yield store
    store.engine.dispose()


def task(task_id="task-1"):
    return {
        "id": task_id,
        "workspace": "space",
        "billing_workspace": "space",
        "assigned_by": "owner",
        "dot": "bud-1",
    }


def config(**overrides):
    values = {"models": {"codex": dict(MODEL)}, "openai_key": OPENAI_SECRET}
    values.update(overrides)
    result = Config(**values)
    result.validate()
    return result


class Recorder:
    def __init__(self, status=200, body=RESPONSE):
        self.requests, self.status, self.body = [], status, body

    def __call__(self, request):
        self.requests.append(request)
        return httpx.Response(self.status, json=self.body)


def inference_rows(store):
    with store.engine.connect() as db:
        return [
            dict(row)
            for row in db.execute(
                text("SELECT run_id,amount,actual,state FROM inference ORDER BY created")
            ).mappings()
        ]


def free_output(store):
    """The Free plan caps output below the client's 4000-token ceiling."""
    return min(4000, store.usage_policy["free"]["output_tokens"])


def run_count(store):
    with store.engine.connect() as db:
        return db.execute(text("SELECT count(*) FROM runs")).scalar()


def test_openai_request_shape_and_settles_cost(ledger):
    recorder = Recorder()
    model = BudModel(config(), ledger, transport=httpx.MockTransport(recorder))
    items = [{"role": "user", "content": "Find the launch notes."}]

    result = model.respond(task(), "You are a Bud.", items, FUNCTIONS)

    request = recorder.requests[0]
    assert request.method == "POST"
    assert str(request.url) == "https://api.openai.com/v1/responses"
    assert request.headers["authorization"] == "Bearer " + OPENAI_SECRET
    assert request.headers["content-type"] == "application/json"
    assert "api-key" not in request.headers
    body = json.loads(request.content)
    assert body == {
        "model": "gpt-5.3-codex",
        "instructions": "You are a Bud.",
        "input": items,
        "tools": FUNCTIONS,
        "max_output_tokens": free_output(ledger),
        "stream": False,
        "store": False,
        "include": ["reasoning.encrypted_content"],
    }
    assert result["text"] == "Looking into it."
    assert result["output_items"] == RESPONSE["output"]
    assert result["usage"] == USAGE

    rows = inference_rows(ledger)
    assert len(rows) == 1
    reserved = math.ceil(
        (
            request_size.estimate(json.loads(request.content)) * MODEL["input_rate"]
            + free_output(ledger) * MODEL["output_rate"]
        )
        / 1_000_000
    )
    assert rows[0]["amount"] == reserved
    assert rows[0]["actual"] == cost(USAGE, MODEL)
    assert rows[0]["state"] == "completed"

    # A later turn reuses the task's single run.
    model.respond(task(), "You are a Bud.", items + result["output_items"], FUNCTIONS)
    assert run_count(ledger) == 1
    rows = inference_rows(ledger)
    assert len(rows) == 2 and rows[0]["run_id"] == rows[1]["run_id"]


def test_azure_switch_uses_endpoint_key_and_deployment(ledger):
    recorder = Recorder()
    settings = config(
        openai_key="",
        bud_model_provider="azure",
        azure_openai_endpoint="https://aedrova-fixture.openai.azure.com/",
        azure_openai_deployment="bud-gpt",
        azure_openai_key=AZURE_SECRET,
    )
    model = BudModel(settings, ledger, transport=httpx.MockTransport(recorder))

    model.respond(task(), "You are a Bud.", [{"role": "user", "content": "Hi"}], FUNCTIONS)

    request = recorder.requests[0]
    assert str(request.url) == "https://aedrova-fixture.openai.azure.com/openai/v1/responses"
    assert request.headers["api-key"] == AZURE_SECRET
    assert "authorization" not in request.headers
    body = json.loads(request.content)
    assert body["model"] == "bud-gpt"
    assert body["max_output_tokens"] == free_output(ledger) and body["store"] is False
    assert inference_rows(ledger)[0]["actual"] == cost(USAGE, MODEL)


def test_budget_denied_propagates_without_call(ledger):
    spend = ledger.run(ledger.create_run("owner", "space", "codex", "other")["token"])
    identifier, _ = ledger.reserve(spend, "spend", 480_000)
    ledger.settle(identifier, 480_000, b"done")
    ledger.end_run(spend["id"], "owner")
    recorder = Recorder()
    model = BudModel(config(), ledger, transport=httpx.MockTransport(recorder))

    with pytest.raises(Denied, match="allowance"):
        model.respond(task(), "You are a Bud.", [{"role": "user", "content": "Hi"}], FUNCTIONS)
    assert recorder.requests == []


def test_task_cost_limit_counts_the_new_reservation(ledger):
    recorder = Recorder()
    model = BudModel(
        config(bud_task_budget_microusd=1000), ledger, transport=httpx.MockTransport(recorder)
    )
    items = [{"role": "user", "content": "Hi"}]
    with pytest.raises(Denied, match="spending limit"):
        model.respond(task(), "You are a Bud.", items, FUNCTIONS)
    assert recorder.requests == []

    model.config.bud_task_budget_microusd = 10_000_000
    model.respond(task(), "You are a Bud.", items, FUNCTIONS)
    first = inference_rows(ledger)[0]
    # Spent so far plus the next worst case must fit; the next request is slightly larger.
    model.config.bud_task_budget_microusd = first["actual"] + first["amount"]
    with pytest.raises(Denied, match="spending limit"):
        model.respond(
            task(), "You are a Bud.", items + [{"role": "user", "content": "x"}], FUNCTIONS
        )
    assert len(recorder.requests) == 1


def test_upstream_failure_settles_zero_without_leaking(ledger):
    recorder = Recorder(status=500, body={"error": {"message": "secret upstream detail"}})
    model = BudModel(config(), ledger, transport=httpx.MockTransport(recorder))

    with pytest.raises(Denied) as error:
        model.respond(task(), "You are a Bud.", [{"role": "user", "content": "Hi"}], FUNCTIONS)

    assert str(error.value) == "The AI service is unavailable right now."
    assert OPENAI_SECRET not in str(error.value)
    row = inference_rows(ledger)[0]
    assert row["actual"] == 0 and row["state"] != "pending"


def test_connection_failure_settles_zero(ledger):
    def refuse(request):
        raise httpx.ConnectError("refused", request=request)

    model = BudModel(config(), ledger, transport=httpx.MockTransport(refuse))
    with pytest.raises(Denied, match="unavailable"):
        model.respond(task(), "You are a Bud.", [{"role": "user", "content": "Hi"}], FUNCTIONS)
    assert inference_rows(ledger)[0]["actual"] == 0


def test_azure_requires_all_settings():
    with pytest.raises(ValueError, match="Azure"):
        Config(bud_model_provider="azure").validate()
    for missing in ("azure_openai_endpoint", "azure_openai_deployment", "azure_openai_key"):
        values = {
            "bud_model_provider": "azure",
            "azure_openai_endpoint": "https://aedrova-fixture.openai.azure.com",
            "azure_openai_deployment": "bud-gpt",
            "azure_openai_key": AZURE_SECRET,
            missing: "",
        }
        with pytest.raises(ValueError, match="Azure") as error:
            Config(**values).validate()
        assert AZURE_SECRET not in str(error.value)
    with pytest.raises(ValueError, match="Azure"):
        Config(
            bud_model_provider="azure",
            azure_openai_endpoint="http://aedrova-fixture.openai.azure.com",
            azure_openai_deployment="bud-gpt",
            azure_openai_key=AZURE_SECRET,
        ).validate()
    with pytest.raises(ValueError, match="provider"):
        Config(bud_model_provider="anthropic").validate()
    assert AZURE_SECRET not in repr(
        Config(azure_openai_key=AZURE_SECRET, bud_model_provider="openai")
    )


def test_bud_config_reads_environment(monkeypatch):
    monkeypatch.setenv("AEDROVA_BUD_MODEL_PROVIDER", "openai")
    monkeypatch.setenv("AEDROVA_BUD_TASK_MAX_STEPS", "12")
    monkeypatch.setenv("AEDROVA_BUD_TASK_BUDGET_MICROUSD", "150000")
    monkeypatch.setenv("AEDROVA_BUD_TASKS_ENABLED", "false")
    loaded = Config.load()
    assert loaded.bud_task_max_steps == 12
    assert loaded.bud_task_budget_microusd == 150000
    assert loaded.bud_tasks_enabled is False


def state_of(store, run_id):
    with store.engine.connect() as db:
        return db.execute(text("SELECT state FROM runs WHERE id=:id"), {"id": run_id}).scalar()


def test_close_ends_the_run_and_next_turn_opens_a_new_one(ledger):
    model = BudModel(config(), ledger, transport=httpx.MockTransport(Recorder()))
    items = [{"role": "user", "content": "Hi"}]
    model.respond(task(), "You are a Bud.", items, FUNCTIONS)
    first = inference_rows(ledger)[0]["run_id"]

    model.close(task())
    assert state_of(ledger, first) == "closed"
    model.close(task())  # Closing again is harmless.

    model.respond(task(), "You are a Bud.", items, FUNCTIONS)
    rows = inference_rows(ledger)
    assert run_count(ledger) == 2 and rows[1]["run_id"] != first


def test_expired_run_is_not_reused(ledger):
    model = BudModel(config(), ledger, transport=httpx.MockTransport(Recorder()))
    items = [{"role": "user", "content": "Hi"}]
    model.respond(task(), "You are a Bud.", items, FUNCTIONS)
    with ledger.engine.begin() as db:
        db.execute(text("UPDATE runs SET expires=1"))

    model.respond(task(), "You are a Bud.", items, FUNCTIONS)
    rows = inference_rows(ledger)
    assert run_count(ledger) == 2 and rows[0]["run_id"] != rows[1]["run_id"]


def test_retry_after_failed_call_succeeds(ledger):
    failing = Recorder(status=503, body={"error": {"message": "busy"}})
    model = BudModel(config(), ledger, transport=httpx.MockTransport(failing))
    items = [{"role": "user", "content": "Hi"}]
    with pytest.raises(Denied, match="unavailable"):
        model.respond(task(), "You are a Bud.", items, FUNCTIONS)

    model.transport = httpx.MockTransport(Recorder())
    result = model.respond(task(), "You are a Bud.", items, FUNCTIONS)
    assert result["text"] == "Looking into it."


def test_same_sequence_replays_the_stored_response(ledger):
    recorder = Recorder()
    model = BudModel(config(), ledger, transport=httpx.MockTransport(recorder))
    items = [{"role": "user", "content": "Hi"}]
    first = model.respond(task(), "You are a Bud.", items, FUNCTIONS, seq=3)
    again = model.respond(task(), "You are a Bud.", items, FUNCTIONS, seq=3)
    assert again == first
    assert len(recorder.requests) == 1
    assert len(inference_rows(ledger)) == 1


def test_parser_error_leaves_no_pending_reservation(ledger):
    broken = {**RESPONSE, "output": [{"type": "message", "content": 5}]}
    model = BudModel(config(), ledger, transport=httpx.MockTransport(Recorder(body=broken)))
    with pytest.raises(Denied, match="unavailable"):
        model.respond(task(), "You are a Bud.", [{"role": "user", "content": "Hi"}], FUNCTIONS)
    row = inference_rows(ledger)[0]
    assert row["state"] != "pending" and row["actual"] == row["amount"]


def test_overall_deadline_charges_reservation_and_denies(ledger):
    def slow(request):
        time.sleep(1.5)
        return httpx.Response(200, json=RESPONSE)

    model = BudModel(config(), ledger, transport=httpx.MockTransport(slow))
    model.config.provider_deadline_seconds = 0.2
    started = time.monotonic()
    with pytest.raises(Denied, match="unavailable"):
        model.respond(task(), "You are a Bud.", [{"role": "user", "content": "Hi"}], FUNCTIONS)
    assert time.monotonic() - started < 1.2
    row = inference_rows(ledger)[0]
    assert row["state"] != "pending" and row["actual"] == row["amount"]


def test_output_limit_is_clamped_to_the_plan(ledger, monkeypatch):
    recorder = Recorder()
    monkeypatch.setattr(
        ledger,
        "run_limits",
        lambda run: {"input_tokens": 200_000, "output_tokens": 1000, "tools": 64},
    )
    model = BudModel(config(), ledger, transport=httpx.MockTransport(recorder))
    model.respond(task(), "You are a Bud.", [{"role": "user", "content": "Hi"}], FUNCTIONS)
    request = recorder.requests[0]
    assert json.loads(request.content)["max_output_tokens"] == 1000
    expected = math.ceil(
        (
            request_size.estimate(json.loads(request.content)) * MODEL["input_rate"]
            + 1000 * MODEL["output_rate"]
        )
        / 1_000_000
    )
    assert inference_rows(ledger)[0]["amount"] == expected


@pytest.mark.parametrize(
    "transport",
    [
        lambda request: httpx.Response(200, json={**RESPONSE, "status": "failed"}),
        lambda request: httpx.Response(200, content=b"{not json"),
        lambda request: (_ for _ in ()).throw(httpx.ReadTimeout("slow", request=request)),
    ],
    ids=["failed", "bad-json", "read-timeout"],
)
def test_uncertain_results_charge_the_full_reservation(ledger, transport):
    model = BudModel(config(), ledger, transport=httpx.MockTransport(transport))
    with pytest.raises(Denied) as error:
        model.respond(task(), "You are a Bud.", [{"role": "user", "content": "Hi"}], FUNCTIONS)
    assert str(error.value) == "The AI service is unavailable right now."
    row = inference_rows(ledger)[0]
    assert row["state"] == "uncertain" and row["actual"] == row["amount"]


def test_create_run_denial_propagates_without_call(ledger):
    recorder = Recorder()
    model = BudModel(config(), ledger, transport=httpx.MockTransport(recorder))
    unfunded = {**task(), "workspace": "no-plan", "billing_workspace": "no-plan"}
    with pytest.raises(Denied, match="plan"):
        model.respond(unfunded, "You are a Bud.", [{"role": "user", "content": "Hi"}], FUNCTIONS)
    assert recorder.requests == []


def test_task_cost_limit_spans_closed_runs(ledger):
    recorder = Recorder()
    model = BudModel(config(), ledger, transport=httpx.MockTransport(recorder))
    items = [{"role": "user", "content": "Hi"}]
    model.respond(task(), "You are a Bud.", items, FUNCTIONS)
    first = inference_rows(ledger)[0]
    model.close(task())
    leased_again = {**task(), "attempts": 5}
    model.config.bud_task_budget_microusd = first["actual"] + first["amount"] - 1
    with pytest.raises(Denied, match="spending limit"):
        model.respond(leased_again, "You are a Bud.", items, FUNCTIONS)
    assert len(recorder.requests) == 1


def test_task_budget_default_and_bounds():
    assert Config().bud_task_budget_microusd == 500_000
    Config(bud_task_budget_microusd=5_000_000).validate()
    for bad in (0, -1, 5_000_001):
        with pytest.raises(ValueError, match="Bud task cost budget"):
            Config(bud_task_budget_microusd=bad).validate()


def test_part_gets_half_the_task_cost_limit(ledger):
    recorder = Recorder()
    model = BudModel(config(), ledger, transport=httpx.MockTransport(recorder))
    items = [{"role": "user", "content": "Hi"}]
    model.respond(task("probe"), "You are a Bud.", items, FUNCTIONS)
    amount = inference_rows(ledger)[0]["amount"]
    model.close(task("probe"))
    # The full limit covers one worst-case call; half of it does not.
    model.config.bud_task_budget_microusd = amount + amount // 2
    part = {**task("part-1"), "parent_id": "parent-1"}
    with pytest.raises(Denied, match="spending limit"):
        model.respond(part, "You are a Bud.", items, FUNCTIONS)
    assert len(recorder.requests) == 1
    model.close(part)
    model.respond({**task("top-1"), "parent_id": None}, "You are a Bud.", items, FUNCTIONS)
    assert len(recorder.requests) == 2


def monitor_task(task_id="report-1"):
    return {**task(task_id), "origin": "monitor"}


def test_monitor_report_budget_default_bounds_and_environment(monkeypatch):
    assert Config().bud_monitor_report_budget_microusd == 100_000
    Config(bud_monitor_report_budget_microusd=1).validate()
    Config(bud_monitor_report_budget_microusd=1_000_000).validate()
    for bad in (0, -1, 1_000_001):
        with pytest.raises(ValueError, match="daily update cost budget"):
            Config(bud_monitor_report_budget_microusd=bad).validate()
    monkeypatch.setenv("AEDROVA_BUD_MONITOR_REPORT_BUDGET_MICROUSD", "75000")
    assert Config.load().bud_monitor_report_budget_microusd == 75000


def test_monitor_task_uses_the_report_budget(ledger):
    recorder = Recorder()
    model = BudModel(config(), ledger, transport=httpx.MockTransport(recorder))
    items = [{"role": "user", "content": "Hi"}]
    model.respond(task("probe"), "You are a Bud.", items, FUNCTIONS)
    amount = inference_rows(ledger)[0]["amount"]
    model.close(task("probe"))
    model.config.bud_task_budget_microusd = 5_000_000
    model.config.bud_monitor_report_budget_microusd = 1
    with pytest.raises(TaskLimit, match="spending limit"):
        model.respond(monitor_task(), "You are a Bud.", items, FUNCTIONS)
    assert len(recorder.requests) == 1
    model.config.bud_monitor_report_budget_microusd = amount
    result = model.respond(monitor_task(), "You are a Bud.", items, FUNCTIONS)
    assert len(recorder.requests) == 2
    assert result["spend"] == {"spent": cost(USAGE, MODEL), "limit": amount}


def test_monitor_call_reserves_a_short_answer(ledger):
    recorder = Recorder()
    model = BudModel(config(), ledger, transport=httpx.MockTransport(recorder))
    items = [{"role": "user", "content": "Hi"}]
    model.respond(monitor_task(), "You are a Bud.", items, FUNCTIONS)
    request = recorder.requests[0]
    body = json.loads(request.content)
    assert body["max_output_tokens"] == min(1500, free_output(ledger))
    expected = math.ceil(
        (request_size.estimate(body) * MODEL["input_rate"] + 1500 * MODEL["output_rate"])
        / 1_000_000
    )
    assert inference_rows(ledger)[0]["amount"] == expected
    assert expected * 2 < Config().bud_monitor_report_budget_microusd  # well under the cap


def test_monitor_call_shrinks_its_output_to_fit_the_cap(ledger):
    recorder = Recorder()
    model = BudModel(config(), ledger, transport=httpx.MockTransport(recorder))
    items = [{"role": "user", "content": "Hi"}]
    model.respond(monitor_task("probe"), "You are a Bud.", items, FUNCTIONS)
    full = inference_rows(ledger)[0]["amount"]
    model.close(monitor_task("probe"))
    # Room for the input and 1200 output tokens, not the usual 1500.
    model.config.bud_monitor_report_budget_microusd = full - 300 * MODEL["output_rate"] // 1_000_000
    model.respond(monitor_task(), "You are a Bud.", items, FUNCTIONS)
    body = json.loads(recorder.requests[1].content)
    assert 1100 <= body["max_output_tokens"] < 1500
    assert inference_rows(ledger)[1]["amount"] <= model.config.bud_monitor_report_budget_microusd
    # Too little room for a useful answer (900 tokens): refused, not shrunk further.
    model.close(monitor_task())
    model.config.bud_monitor_report_budget_microusd = full - 600 * MODEL["output_rate"] // 1_000_000
    with pytest.raises(TaskLimit):
        model.respond(monitor_task("report-2"), "You are a Bud.", items, FUNCTIONS)
    assert len(recorder.requests) == 2


def test_team_budget_refusals_pass_through_typed(ledger):
    spend = ledger.run(ledger.create_run("owner", "space", "codex", "other")["token"])
    identifier, _ = ledger.reserve(spend, "spend", 480_000)
    ledger.settle(identifier, 480_000, b"done")
    ledger.end_run(spend["id"], "owner")
    recorder = Recorder()
    model = BudModel(config(), ledger, transport=httpx.MockTransport(recorder))
    items = [{"role": "user", "content": "Hi"}]
    with pytest.raises(BudgetExhausted, match="allowance"):
        model.respond(monitor_task(), "You are a Bud.", items, FUNCTIONS)
    assert recorder.requests == []


def test_free_allowance_refusal_in_reserve_is_budget_exhausted(ledger):
    run = ledger.run(ledger.create_run("owner", "space", "codex", "other")["token"])
    identifier, _ = ledger.reserve(run, "spend", 480_000)
    ledger.settle(identifier, 480_000, b"done")
    with pytest.raises(BudgetExhausted, match="Free AI allowance"):
        ledger.reserve(run, "more", 100_000)


@pytest.mark.parametrize(
    "error, kind",
    [
        (BudgetExhausted("Monthly AI budget reached."), BudgetExhausted),
        (ShortOfBudget("Not enough included AI remains for this request."), ShortOfBudget),
        (Denied("Your subscription is not active."), Denied),
    ],
)
def test_reserve_refusals_keep_their_type(ledger, monkeypatch, error, kind):
    def refuse(*args, **kwargs):
        raise error

    monkeypatch.setattr(ledger, "reserve", refuse)
    model = BudModel(config(), ledger, transport=httpx.MockTransport(Recorder()))
    with pytest.raises(Denied) as caught:
        model.respond(monitor_task(), "You are a Bud.", [{"role": "user", "content": "Hi"}], [])
    assert type(caught.value) is kind


def test_all_six_buds_use_the_configured_quality_profile(ledger):
    from pathlib import Path

    models = json.loads((Path(__file__).parents[1] / "config/models.openai.json").read_text())
    recorder = Recorder()
    model = BudModel(config(models=models), ledger, transport=httpx.MockTransport(recorder))
    for role in ("Builder", "Designer", "Marketer", "Finance", "Researcher", "Product"):
        assignment = {**task("task-" + role), "dot": "bud-" + role}
        result = model.respond(
            assignment,
            "You are the " + role + " Bud.",
            [{"role": "user", "content": "Report a finding."}],
            FUNCTIONS,
        )
        assert result["output_items"]
        model.close(assignment)
    assert len(recorder.requests) == 6
    for request in recorder.requests:
        body = json.loads(request.content)
        assert body["model"] == "gpt-6.2-sol"
        assert body["reasoning"] == {"effort": "max"}
        assert body["include"] == ["reasoning.encrypted_content"]


def test_free_bud_uses_haiku_and_carries_tool_results_forward(ledger, monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(ledger, "member_plan", lambda *_: "free")
    models = json.loads((Path(__file__).parents[1] / "config/models.anthropic.json").read_text())
    recorder = Recorder(
        body={
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 100, "output_tokens": 20},
            "content": [
                {"type": "thinking", "thinking": "Check the result.", "signature": "signed"},
                {
                    "type": "tool_use",
                    "id": "toolu_1",
                    "name": "record_finding",
                    "input": {"summary": "Confirmed"},
                },
            ],
        }
    )
    model = BudModel(
        config(models=models, anthropic_key="fixture-anthropic"),
        ledger,
        transport=httpx.MockTransport(recorder),
    )
    items = [{"role": "user", "content": "Look at the report."}]
    first = model.respond(task(), "Finance Bud.", items, FUNCTIONS)
    model.respond(
        task(),
        "Finance Bud.",
        [
            *items,
            *first["output_items"],
            {"type": "function_call_output", "call_id": "toolu_1", "output": "Saved."},
        ],
        FUNCTIONS,
    )
    for request in recorder.requests:
        assert request.url.host == "api.anthropic.com"
        assert json.loads(request.content)["model"] == "claude-haiku-5-5"
    second = json.loads(recorder.requests[1].content)
    assert second["messages"][-2]["content"][0]["signature"] == "signed"
    assert second["messages"][-1]["content"][0]["tool_use_id"] == "toolu_1"
