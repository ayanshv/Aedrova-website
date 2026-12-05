"""Bud model client: provider switch and gateway-equal accounting. No real model is contacted."""

import json
import math

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text

from aedrova_site.bud_tasks.model import BudModel
from aedrova_site.config import Config
from aedrova_site.gateway import cost
from aedrova_site.store import Denied, Store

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
def ledger(tmp_path):
    store = Store(
        f"sqlite:///{tmp_path / 'model.sqlite'}",
        Fernet.generate_key().decode(),
        free_enabled=True,
    )
    store.activate_free("owner", "space")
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
        "max_output_tokens": 4000,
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
        ((len(request.content) + 8192) * MODEL["input_rate"] + 4000 * MODEL["output_rate"])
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
    assert body["max_output_tokens"] == 4000 and body["store"] is False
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


def test_task_cost_limit_stops_before_call(ledger):
    recorder = Recorder()
    model = BudModel(
        config(bud_task_budget_microusd=1000), ledger, transport=httpx.MockTransport(recorder)
    )
    items = [{"role": "user", "content": "Hi"}]
    model.respond(task(), "You are a Bud.", items, FUNCTIONS)
    with pytest.raises(Denied, match="spending limit"):
        model.respond(task(), "You are a Bud.", items + [{"role": "user", "content": "x"}], [])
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
