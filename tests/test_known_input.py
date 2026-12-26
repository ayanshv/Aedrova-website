"""A build's next step is measured from the provider's own count of the step before it."""

import hashlib
import json
import math
import threading

import pytest
from sqlalchemy import text
from test_access_gateway import client, upstream  # noqa: F401
from test_openrouter import ASTRA, PATH, SOL, app, run  # noqa: F401

from aedrova_site import known_input, request_size
from aedrova_site import openrouter as router

REAL = 7000
PROSE = "Build a small expense tracker with a monthly report. "
TASK = {"role": "user", "content": PROSE * 700}
CALL = {"type": "function_call", "name": "shell", "call_id": "c1", "arguments": '{"cmd":"ls"}'}
OUTPUT = {"type": "function_call_output", "call_id": "c1", "output": "a.py\nb.py\n" * 20}


def reply(monkeypatch, tokens=REAL, kind="response.completed", **usage):
    usage = {"input_tokens": tokens, "output_tokens": 20, "cost": 0.001, **usage}
    event = {"type": kind, "response": {"usage": usage}}
    return upstream(monkeypatch, ("data: " + json.dumps(event) + "\n\n").encode())


def headers(app, **options):  # noqa: F811
    access = run(app, workflow="build", model="or-openai.gpt-6.2-sol", **options)
    return {"Authorization": "Bearer " + access["token"]}


def send(app, auth, items, **extra):  # noqa: F811
    body = {"input": items, "instructions": "Build it.", "stream": True, **extra}
    response = app.post(PATH, headers=auth, json=body)
    assert response.status_code == 200, response.text
    return response


def holds(app):  # noqa: F811
    """Every hold, in the order the requests were made."""
    with app.app.state.store.tx() as db:
        return list(db.scalars(text("select amount from inference order by rowid")))


def hold(body, tokens):
    rates = router.bounded_rates(router.MODELS[body["model"]], tokens)
    return math.ceil(
        (tokens * rates["cache_write_rate"] + body["max_output_tokens"] * rates["output_rate"])
        / 1_000_000
    )


def sent(calls, index=-1):
    return json.loads(calls[index][1]["content"])


def test_every_shorter_history_has_the_fingerprint_it_was_stored_under():
    body = {
        "model": "m",
        "input": [TASK, CALL, {"text": 'é "quoted" \\ ✓ \u0001'}, OUTPUT],
        "tools": [{"name": "input"}],
        "instructions": '"input":[]',
        "zeta": None,
    }
    found = dict(known_input.earlier(body))
    assert sorted(found) == [1, 2, 3]
    for size, value in found.items():
        shorter = {**body, "input": body["input"][:size]}
        encoded = json.dumps(shorter, sort_keys=True, separators=(",", ":")).encode()
        assert value == hashlib.sha256(b"response:" + encoded).hexdigest()


@pytest.mark.parametrize("items", ["text", None, [], [TASK]])
def test_a_request_without_earlier_history_has_nothing_to_look_up(items):
    assert known_input.earlier({"input": items}) == []


def test_the_next_step_starts_from_the_providers_count(app, monkeypatch):  # noqa: F811
    calls = reply(monkeypatch)
    auth = headers(app)
    send(app, auth, [TASK])
    send(app, auth, [TASK, CALL, OUTPUT])
    added = request_size.added([CALL, OUTPUT])
    tokens = math.ceil((REAL + added) * known_input.MARGIN)
    assert REAL < tokens < request_size.estimate(sent(calls)) * 0.6
    assert holds(app)[1] == hold(sent(calls), tokens)


def test_the_latest_matching_step_is_used(app, monkeypatch):  # noqa: F811
    reply(monkeypatch, 7000)
    auth = headers(app)
    send(app, auth, [TASK])
    reply(monkeypatch, 7100)
    send(app, auth, [TASK, CALL, OUTPUT])
    calls = reply(monkeypatch, 7200)
    again = {**CALL, "call_id": "c2"}
    send(app, auth, [TASK, CALL, OUTPUT, again])
    tokens = math.ceil((7100 + request_size.added([again])) * known_input.MARGIN)
    assert holds(app)[2] == hold(sent(calls), tokens)


CHANGED = {
    "edited history": ([{**TASK, "content": TASK["content"] + "!"}, CALL, OUTPUT], {}),
    "removed history": ([CALL, OUTPUT, OUTPUT], {}),
    "reordered history": ([CALL, TASK, OUTPUT], {}),
    "other instructions": ([TASK, CALL, OUTPUT], {"instructions": "Something else."}),
    "other tools": (
        [TASK, CALL, OUTPUT],
        {"tools": [{"type": "function", "name": "x", "parameters": {}}]},
    ),
}


@pytest.mark.parametrize("change", CHANGED)
def test_a_changed_history_gets_the_normal_estimate(app, monkeypatch, change):  # noqa: F811
    calls = reply(monkeypatch)
    auth = headers(app)
    send(app, auth, [TASK])
    items, extra = CHANGED[change]
    send(app, auth, items, **extra)
    assert holds(app)[1] == hold(sent(calls), request_size.estimate(sent(calls)))


def test_a_client_cannot_supply_a_count(app, monkeypatch):  # noqa: F811
    calls = reply(monkeypatch)
    usage = {"input_tokens": 1, "output_tokens": 1}
    send(app, headers(app), [TASK, {**CALL, "usage": usage}], usage=usage, input_tokens=1)
    assert holds(app)[0] == hold(sent(calls), request_size.estimate(sent(calls)))


def test_a_switched_model_gets_the_normal_estimate(app, monkeypatch):  # noqa: F811
    calls = reply(monkeypatch)
    auth = headers(app)
    send(app, auth, [TASK])
    store = app.app.state.store
    with store.tx() as db:
        db.execute(text("UPDATE inference_details SET model='another-model'"))
    send(app, auth, [TASK, CALL])
    assert holds(app)[1] == hold(sent(calls), request_size.estimate(sent(calls)))
    first = {**sent(calls, 0), "model": ASTRA}  # and the model is part of the fingerprint too
    assert dict(known_input.earlier({**first, "input": [TASK, CALL]})) != dict(
        known_input.earlier({**sent(calls, 0), "input": [TASK, CALL]})
    )


def test_another_run_or_account_never_matches(app, monkeypatch):  # noqa: F811
    calls = reply(monkeypatch)
    send(app, headers(app), [TASK])
    store = app.app.state.store
    with store.tx() as db:
        mine = dict(db.execute(text("SELECT id,user_id FROM runs")).mappings().one())
    hashes = [value for _, value in known_input.earlier({**sent(calls), "input": [TASK, CALL]})]
    model = db_model(store)
    assert store.counted_input(mine, model, hashes)
    assert not store.counted_input({**mine, "id": "another-run"}, model, hashes)
    assert not store.counted_input({**mine, "user_id": "user-b"}, model, hashes)
    store.end_run(mine["id"], "user-a")
    auth = headers(app, request_id="router-request-00002")
    send(app, auth, [TASK, CALL])
    assert holds(app)[1] == hold(sent(calls), request_size.estimate(sent(calls)))


def db_model(store):
    with store.tx() as db:
        return db.scalar(text("SELECT model FROM inference_details"))


@pytest.mark.parametrize(
    "tokens,kind,usage",
    [
        (None, "response.completed", {}),
        (0, "response.completed", {}),
        (True, "response.completed", {}),
        (REAL, "response.incomplete", {}),
        (REAL, "response.failed", {}),
        # A provider that leaves cached tokens out of its input count.
        (REAL, "response.completed", {"input_tokens_details": {"cached_tokens": 9000}}),
        (1200, "response.completed", {}),  # too far below the estimate to believe
    ],
)
def test_a_count_that_is_missing_unfinished_or_implausible_is_not_used(
    app,  # noqa: F811
    monkeypatch,
    tokens,
    kind,
    usage,
):
    calls = reply(monkeypatch, tokens, kind, **usage)
    auth = headers(app)
    send(app, auth, [TASK])
    send(app, auth, [TASK, CALL])
    assert holds(app)[1] == hold(sent(calls), request_size.estimate(sent(calls)))


def test_a_request_still_running_is_never_a_source(app, monkeypatch):  # noqa: F811
    """The second of two overlapping requests is refused, and nothing is read from the first."""
    reply(monkeypatch)
    auth = headers(app)
    send(app, auth, [TASK])
    store = app.app.state.store
    with store.tx() as db:
        db.execute(text("UPDATE inference SET state='pending'"))
        row = dict(db.execute(text("SELECT id,user_id FROM runs")).mappings().one())
    seen = []
    real = store.counted_input
    monkeypatch.setattr(store, "counted_input", lambda *args: seen.append(real(*args)) or seen[-1])
    refused = app.post(
        PATH, headers=auth, json={"input": [TASK, CALL], "instructions": "Build it."}
    )
    assert refused.status_code == 403 and "already has a model request running" in refused.text
    assert row and seen == [{}]


def test_overlapping_requests_all_read_the_same_settled_count(app, monkeypatch):  # noqa: F811
    calls = reply(monkeypatch)
    send(app, headers(app), [TASK])
    store = app.app.state.store
    with store.tx() as db:
        mine = dict(db.execute(text("SELECT id,user_id FROM runs")).mappings().one())
    model, answers = db_model(store), []
    body = {**sent(calls), "input": [TASK, CALL]}

    def measure():
        answers.append(known_input.tokens(store, mine, model, body))

    threads = [threading.Thread(target=measure) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    expected = math.ceil((REAL + request_size.added([CALL])) * known_input.MARGIN)
    assert answers == [expected] * 8


def test_new_reasoning_is_never_counted_below_what_the_model_reported(app, monkeypatch):  # noqa: F811
    calls = reply(monkeypatch, output_tokens_details={"reasoning_tokens": 5000})
    auth = headers(app)
    thought = {"type": "reasoning", "summary": [], "encrypted_content": "gAAA" + "x1Y" * 600}
    send(app, auth, [TASK])
    send(app, auth, [TASK, thought, CALL])
    blob = request_size.sealed_tokens(thought["encrypted_content"])
    assert blob < 5000
    added = request_size.added([thought, CALL]) + 5000 - blob
    tokens = math.ceil((REAL + added) * known_input.MARGIN)
    assert holds(app)[1] == hold(sent(calls), tokens)


def test_sealed_reasoning_is_counted_at_a_third_and_only_there():
    blob = "gAAAAABx" * 750
    thought = {"type": "reasoning", "summary": [], "encrypted_content": blob}
    empty = {**thought, "encrypted_content": ""}
    difference = request_size.estimate({"input": [thought]}) - request_size.estimate(
        {"input": [empty]}
    )
    assert difference == math.ceil(len(blob) / 3)
    elsewhere = {"type": "message", "encrypted_content": blob}
    assert request_size.estimate({"input": [elsewhere]}) >= len(blob)


def test_the_model_window_check_ignores_a_recorded_count(app, monkeypatch):  # noqa: F811
    calls = reply(monkeypatch)
    auth = headers(app)
    send(app, auth, [TASK])
    size = request_size.ceiling(sent(calls))
    small = {**router.MODELS[SOL], "max_input_tokens": size + sent(calls)["max_output_tokens"]}
    monkeypatch.setitem(router.MODELS, SOL, small)
    body = {"input": [TASK, CALL, OUTPUT], "instructions": "Build it.", "stream": True}
    refused = app.post(PATH, headers=auth, json=body)
    assert refused.status_code == 403 and "context limit" in refused.text
    assert len(calls) == 1


def test_a_long_build_reaches_the_plan_limit_by_real_tokens(app, monkeypatch):  # noqa: F811
    """96,000 tokens is the Pro limit. The estimate alone would refuse this second step."""
    calls = reply(monkeypatch, 60_000)
    auth = headers(app)
    big = {"role": "user", "content": "x=(1);" * 15_000}
    assert request_size.estimate({"input": [big]}) < 96_000
    send(app, auth, [big])
    more = {**OUTPUT, "output": "x=(1);" * 2000}
    body = {**sent(calls), "input": [big, CALL, more]}
    assert request_size.estimate(body) > 96_000
    send(app, auth, [big, CALL, more])
    assert len(calls) == 2
