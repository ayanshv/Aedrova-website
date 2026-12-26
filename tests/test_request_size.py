"""How a model request is measured, and what an unfinished reply is charged.

QWEN_COUNTS were taken once with a real tokenizer (Qwen3, which spends one token per digit). No
tokenizer file ships with the service, so the figures, rounded up, are recorded here.
"""

import base64
import json
import math

import httpx
import pytest
from sqlalchemy import text
from test_access_gateway import begin, client, upstream  # noqa: F401
from test_bud_model import (  # noqa: F401
    FUNCTIONS,
    MODEL,
    RESPONSE,
    config,
    inference_rows,
    ledger,
    task,
)
from test_openrouter import APPROVED, PATH, SOL, app, run  # noqa: F401

from aedrova_site import openrouter as router
from aedrova_site import request_size
from aedrova_site.bud_tasks.model import BudModel
from aedrova_site.config import Config
from aedrova_site.gateway import cost
from aedrova_site.store import Denied

QWEN_COUNTS = {
    "Build a small expense tracker with a monthly report. ": 11,
    "def total(rows):\n    return sum(row['amount'] for row in rows if row['paid'])\n": 20,
    '{"type": "object", "properties": {"path": {"type": "string"}}, "required": ["path"]}': 25,
    "请帮我建立一个简单的网页应用程序，用来记录每天的支出并生成月度报告。": 19,
    "Создай простое приложение для учёта ежедневных расходов и отчётов. ": 24,
    "أنشئ تطبيقا بسيطا لتسجيل المصروفات اليومية وإنشاء تقارير شهرية. ": 26,
    "दैनिक खर्च दर्ज करने के लिए एक सरल ऐप बनाएं। ": 43,
    "👩‍👩‍👧‍👦🏳️‍🌈🧑🏽‍💻🚀✨": 22,
    "2026-12-25T20:43:44.123456Z 0123456789 ": 39,
}


def png(width, height, size=300_000):
    header = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
    body = header + width.to_bytes(4, "big") + height.to_bytes(4, "big")
    data = body + b"\x07" * size + b"IEND\xaeB`\x82"
    return {
        "type": "input_image",
        "image_url": "data:image/png;base64," + base64.b64encode(data).decode(),
    }


def message(content):
    return {"input": [{"role": "user", "content": content}]}


def content_tokens(value):
    """The estimate for some text without the fixed allowance around it."""
    return request_size.estimate(message(value * 50)) - request_size.estimate(message(""))


@pytest.mark.parametrize("sample", QWEN_COUNTS)
def test_estimate_is_above_a_real_tokenizer_and_below_the_old_byte_count(sample):
    estimate = content_tokens(sample)
    assert estimate >= QWEN_COUNTS[sample] * 50
    if not sample.startswith("2026"):  # digits really can cost one token each
        assert estimate <= len(json.dumps(sample * 50)) * 0.85


def test_dense_text_is_counted_at_one_token_a_character():
    packed = base64.b64encode(bytes(range(256)) * 20).decode()
    for dense in (packed, "7" * 5000, "deadbeef" * 500, "qzxjkvwpq" * 400):
        added = request_size.estimate(message(dense)) - request_size.estimate(message(""))
        assert added >= len(dense)


def test_ceiling_is_never_below_the_decoded_bytes():
    for value in ("a" * 9000, "支" * 3000, "🚀" * 1000, "\n" * 5000, "\ud800" * 10):
        assert request_size.ceiling(message(value)) >= len(value.encode("utf-8", "surrogatepass"))


def test_tool_definitions_are_counted():
    without = request_size.estimate(message("hello"))
    assert request_size.estimate({**message("hello"), "tools": FUNCTIONS}) >= without + 40


@pytest.mark.parametrize(
    "width,height,most",
    # Published per-image costs at full detail: Claude 28 px patches up to 4,784 tokens, and
    # OpenAI 32 px patches times 1.2.
    [(1, 1, 1), (1280, 800, 1334), (1920, 1080, 2691), (4096, 4096, 19661)],
)
def test_an_image_is_counted_by_its_dimensions_not_its_encoding(width, height, most):
    blank = request_size.estimate(message([{"type": "input_text", "text": ""}]))
    small = request_size.estimate(message([png(width, height, 1000)])) - blank
    large = request_size.estimate(message([png(width, height, 900_000)])) - blank
    assert small == large and most <= large <= max(3000, most * 1.5)


def test_an_unreadable_image_is_counted_as_text():
    bad = {"type": "input_image", "image_url": "data:image/png;base64," + "QUJD" * 5000}
    assert request_size.estimate(message([bad])) >= 20_000


def sent(calls):
    return json.loads(calls[-1][1]["content"])


def ledger_row(app):  # noqa: F811
    with app.app.state.store.tx() as db:
        return dict(db.execute(text("select amount,actual,state from inference")).mappings().one())


def event(kind, **response):
    return ("data: " + json.dumps({"type": kind, "response": response}) + "\n\n").encode()


def start(app, **options):  # noqa: F811
    access = run(app, workflow="build", **options)
    return {"Authorization": "Bearer " + access["token"]}


PROSE = "Build a small expense tracker with a monthly report. "


def test_a_request_inside_the_plan_limit_is_no_longer_refused_by_its_bytes(app, monkeypatch):  # noqa: F811
    headers = start(app)
    calls = upstream(monkeypatch, event("response.completed", usage={"cost": 0.001}))
    words = PROSE * 2500  # 132,500 characters, about 25,000 real tokens; Pro allows 96,000.
    response = app.post(PATH, headers=headers, json={"input": words, "stream": True})
    assert response.status_code == 200, response.text
    assert len(calls) == 1


def test_a_request_over_the_plan_limit_is_still_refused(app, monkeypatch):  # noqa: F811
    headers = start(app)
    calls = upstream(monkeypatch, b"")
    for value in ("7" * 96_000, "支" * 33_000, PROSE * 12_000):
        response = app.post(PATH, headers=headers, json={"input": value, "stream": True})
        assert response.status_code == 403 and "context limit" in response.text
    assert not calls


def test_nothing_that_could_overflow_the_model_window_is_sent(app, monkeypatch):  # noqa: F811
    """The window check uses bytes: a token is never shorter than one."""
    small = {**router.MODELS[SOL], "max_input_tokens": 60_000}
    monkeypatch.setitem(router.MODELS, SOL, small)
    app.app.state.config.openrouter_approved = {SOL: ["high"]}
    headers = start(app)
    calls = upstream(monkeypatch, event("response.completed", usage={"cost": 0.001}))
    refused = app.post(PATH, headers=headers, json={"input": "word " * 12_000, "stream": True})
    assert refused.status_code == 403 and not calls
    allowed = app.post(PATH, headers=headers, json={"input": "word " * 8_000, "stream": True})
    assert allowed.status_code == 200 and len(calls) == 1


def test_a_screenshot_does_not_use_up_the_plan_limit(app, monkeypatch):  # noqa: F811
    cfg = app.app.state.config
    cfg.openrouter_extensions = {SOL: ["screenshots"]}
    headers = start(app, model="auto", task_kind="visual")
    calls = upstream(monkeypatch, event("response.completed", usage={"cost": 0.001}))
    body = {**message([png(1280, 800)]), "stream": True}
    response = app.post(PATH, headers=headers, json=body)
    assert response.status_code == 200 and len(calls) == 1, response.text


def test_the_hold_prices_the_estimate_and_the_full_output(app, monkeypatch):  # noqa: F811
    headers = start(app)
    calls = upstream(monkeypatch, event("response.completed", usage={"cost": 0.001}))
    app.post(PATH, headers=headers, json={"input": PROSE * 500, "stream": True})
    body = sent(calls)
    tokens = request_size.estimate(body)
    rates = router.bounded_rates(router.MODELS[body["model"]], tokens)
    expected = math.ceil(
        (tokens * rates["cache_write_rate"] + body["max_output_tokens"] * rates["output_rate"])
        / 1_000_000
    )
    assert ledger_row(app) == {"amount": expected, "actual": 1000, "state": "completed"}
    assert tokens < len(calls[-1][1]["content"]) * 0.7


@pytest.mark.parametrize("streaming", [True, False])
def test_a_cut_off_reply_is_charged_what_the_provider_reports(app, monkeypatch, streaming):  # noqa: F811
    headers = start(app)
    result = {
        "status": "incomplete",
        "incomplete_details": {"reason": "max_output_tokens"},
        "usage": {"input_tokens": 900, "output_tokens": 8192, "cost": 0.0123},
    }
    data = event("response.incomplete", **result) if streaming else json.dumps(result).encode()
    calls = upstream(monkeypatch, data)
    body = {"input": "hello", "stream": streaming}
    first = app.post(PATH, headers=headers, json=body)
    assert first.status_code == 200
    row = ledger_row(app)
    assert row["actual"] == 12_300 < row["amount"]
    # It is not a finished answer, so it is never replayed as one.
    assert row["state"] == "uncertain"
    assert app.post(PATH, headers=headers, json=body).status_code == 403 and len(calls) == 1


@pytest.mark.parametrize(
    "data",
    [
        event("response.created", usage=None),
        event("response.incomplete", usage=None),
        event("response.incomplete", usage={}),
        event("response.incomplete", usage={"input_tokens": 0, "output_tokens": 0, "cost": 0}),
        event("response.incomplete", usage={"cost": "NaN"}),
        event("response.failed", usage={"cost": 0.0001}),
    ],
    ids=["interrupted", "no-usage", "empty-usage", "zero-usage", "bad-cost", "failed"],
)
def test_an_unfinished_reply_without_real_usage_keeps_the_full_hold(app, monkeypatch, data):  # noqa: F811
    headers = start(app)
    upstream(monkeypatch, data)
    app.post(PATH, headers=headers, json={"input": "hello", "stream": True})
    row = ledger_row(app)
    assert row["actual"] == row["amount"] > 0 and row["state"] == "uncertain"


def test_a_partial_claude_stream_keeps_the_full_hold(client, monkeypatch):  # noqa: F811
    """message_start already carries usage, but it is not the final count."""
    access = begin(client, "claude_code")
    usage = {"input_tokens": 50, "output_tokens": 1}
    data = {"type": "message_start", "message": {"usage": usage}}
    upstream(monkeypatch, ("data: " + json.dumps(data) + "\n\n").encode())
    client.post(
        "/gateway/claude_code/v1/messages",
        headers={"Authorization": "Bearer " + access["token"]},
        json={"messages": [{"role": "user", "content": "hello"}], "stream": True},
    )
    row = ledger_row(client)
    assert row["actual"] == row["amount"] > 0


def bud(ledger, body):  # noqa: F811
    reply = httpx.MockTransport(lambda _: httpx.Response(200, json=body))
    return BudModel(config(), ledger, transport=reply)


def test_a_cut_off_bud_reply_is_charged_what_the_provider_reports(ledger):  # noqa: F811
    model = bud(ledger, {**RESPONSE, "status": "incomplete"})
    with pytest.raises(Denied, match="unavailable"):
        model.respond(task(), "You are a Bud.", [{"role": "user", "content": "Hi"}], FUNCTIONS)
    row = inference_rows(ledger)[0]
    assert row["actual"] == cost(RESPONSE["usage"], MODEL) < row["amount"]
    assert row["state"] == "uncertain"


@pytest.mark.parametrize("usage", [{}, None, {"input_tokens": 0, "output_tokens": 0}])
def test_a_cut_off_bud_reply_without_usage_keeps_the_full_hold(ledger, usage):  # noqa: F811
    model = bud(ledger, {**RESPONSE, "status": "incomplete", "usage": usage})
    with pytest.raises(Denied, match="unavailable"):
        model.respond(task(), "You are a Bud.", [{"role": "user", "content": "Hi"}], FUNCTIONS)
    row = inference_rows(ledger)[0]
    assert row["actual"] == row["amount"]


def test_a_bud_task_is_measured_by_tokens_not_bytes(ledger):  # noqa: F811
    limit = ledger.usage_policy["free"]["input_tokens"]
    words = PROSE * 800  # 42,400 characters, about 8,000 real tokens; Free allows 32,000.
    assert len(words) > limit
    model = bud(ledger, RESPONSE)
    items = [{"role": "user", "content": words}]
    assert model.respond(task(), "You are a Bud.", items, FUNCTIONS)["text"]
    with pytest.raises(Denied, match="too long"):
        model.respond(task(), "You are a Bud.", [{"role": "user", "content": "7" * limit}], [])


def test_a_routed_bud_task_never_overflows_the_model_window(ledger, monkeypatch):  # noqa: F811
    small = {**router.MODELS[SOL], "max_input_tokens": 40_000}
    monkeypatch.setitem(router.MODELS, SOL, small)
    cfg = Config(
        openrouter_enabled=True,
        openrouter_key="secret-testing",
        openrouter_approved={SOL: APPROVED[SOL]},
    )
    calls = []
    reply = httpx.MockTransport(lambda request: calls.append(request))
    model = BudModel(cfg, ledger, transport=reply)
    with pytest.raises(Denied, match="context window"):
        items = [{"role": "user", "content": "word " * 8_000}]
        model.respond(task(), "You are a Bud.", items, [])
    assert not calls
