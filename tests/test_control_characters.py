"""Terminal output may hold control characters. A build must not end because of one."""

import json

import httpx
import pytest
from test_access_gateway import begin
from test_access_gateway import client as gateway_client  # noqa: F401

from aedrova_site import gateway, plain_text

URL = "/gateway/codex/v1/responses"
# The last step of a real build that was refused: Ctrl+D in a terminal draws two backspaces.
TERMINAL = "calc > ^D\b\b\r\nCalculator closed.\r\n"


@pytest.fixture
def send(request, monkeypatch):
    client = request.getfixturevalue("gateway_client")
    seen = []

    def answer(upstream):
        seen.append(json.loads(upstream.content))
        return httpx.Response(
            200,
            json={"status": "completed", "usage": {"input_tokens": 5, "output_tokens": 1}},
        )

    real = httpx.AsyncClient
    monkeypatch.setattr(
        gateway.httpx,
        "AsyncClient",
        lambda *a, **k: real(transport=httpx.MockTransport(answer)),
    )
    token = begin(client)["token"]

    def post(body, **headers):
        content = body if isinstance(body, bytes) else json.dumps(body).encode()
        return client.post(
            URL, content=content, headers={"Authorization": "Bearer " + token, **headers}
        )

    post.seen = seen
    return post


def step(output):
    arguments = json.dumps({"session_id": 1, "chars": "\u0004"})
    return [
        {"type": "message", "role": "user", "content": [{"type": "input_text", "text": "Go on"}]},
        {"type": "function_call", "name": "write_stdin", "call_id": "c1", "arguments": arguments},
        {"type": "function_call_output", "call_id": "c1", "output": output},
    ]


def test_the_request_that_ended_a_real_build_now_reaches_the_model(send):
    result = send({"input": step(TERMINAL), "tools": []})
    assert result.status_code == 200, result.text
    sent = send.seen[0]["input"]
    assert sent[2]["output"] == "calc > ^D^H^H\r\nCalculator closed.\r\n"
    assert sent[:2] == step(TERMINAL)[:2]  # the rest is as it was


@pytest.mark.parametrize(
    "item",
    [
        {"role": "user", "content": "a\x1b[31mb"},
        {"role": "user", "content": [{"type": "input_text", "text": "a\x00b"}]},
        {"type": "function_call_output", "call_id": "c", "output": [{"text": "a\x07b"}]},
        {"type": "custom_tool_call", "call_id": "c", "name": "apply_patch", "input": "a\x0cb"},
        {"type": "function_call_output", "call_id": "c", "output": "a\ud83db"},
    ],
)
def test_every_kind_of_text_is_made_safe(send, item):
    result = send({"input": [item], "tools": []})
    assert result.status_code == 200, result.text
    text = json.dumps(send.seen[0]["input"], ensure_ascii=False)
    assert not plain_text.unsafe(json.loads(text)[0].get("name", ""))
    for bad in ("\\u001b", "\\u0000", "\\u0007", "\\f", "\ud83d"):
        assert bad not in text


def test_nothing_disappears_and_ordinary_text_is_untouched():
    assert plain_text.visible("sk-ab\bc") == "sk-ab^Hc"  # a backspace never erases or joins
    assert plain_text.visible("tab\tline\r\nend é ✓ 😀") == "tab\tline\r\nend é ✓ 😀"
    assert plain_text.visible("\ud83d\ude00 \ud83d") == "😀 \ufffd"


@pytest.mark.parametrize(
    "body",
    [
        {"input": [{"type": "function_call_output", "call_id": "c\b", "output": "x"}]},
        {"input": [{"type": "function_call", "name": "a\x00", "call_id": "c", "arguments": "{}"}]},
        {"input": [{"type": "mess\x1bage", "role": "user", "content": "x"}]},
        {"input": "x", "tools": [{"type": "function", "name": "a\x07"}]},
        {"input": "x", "model": "m\b"},
        {"input": [{"role": "user", "content": "x", "k\b": "y"}]},
        {"input": [{"role": "user", "content": [{"text": {"name": "secret-name\b"}}]}]},
    ],
)
def test_names_ids_and_keys_stay_strict_and_say_why(send, body):
    result = send({"tools": [], **body})
    assert result.status_code == 403
    assert "control character" in result.json()["error"]
    assert "secret-name" not in result.text
    assert not send.seen


@pytest.mark.parametrize(
    "body",
    [
        b'{"input":"a\\u0008b","n":NaN}',
        b'{"input":"raw \x08 byte"}',
        b'{"input":',
        json.dumps({"input": ["a\b"] * 20001}).encode(),
        ('{"input":' + "[" * 70 + '"\\u0008"' + "]" * 70 + "}").encode(),
    ],
)
def test_malformed_large_and_deep_requests_are_still_refused(send, body):
    result = send(body)
    assert result.status_code == 403
    assert "Malformed request" in result.json()["error"]
    assert not send.seen


def test_the_body_limit_still_comes_first(send):
    assert send(b'{"input":"' + b"\\u0008" * 1_500_000 + b'"}').status_code == 413


def test_cleaning_never_makes_a_request_larger(send):
    text = "é✓😀" * 1000 + "\b"
    raw = json.dumps({"input": text}, ensure_ascii=False).encode()
    cleaned, changed = plain_text.clean_request(json.loads(raw))
    assert changed and len(plain_text.dump(cleaned)) <= len(raw)


def test_tool_arguments_sent_as_an_object_are_text_too():
    body = {
        "messages": [
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "t", "input": {"command": ["a\b"]}}],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "t", "content": "b\x1b"}],
            },
        ]
    }
    cleaned, _ = plain_text.clean_request(body)
    assert cleaned["messages"][0]["content"][0]["input"] == {"command": ["a^H"]}
    assert cleaned["messages"][1]["content"][0]["content"] == "b^["


def test_other_addresses_keep_refusing_and_say_why(request):
    client = request.getfixturevalue("gateway_client")
    result = client.post("/api/waitlist", json={"text": "private\b"})
    assert result.status_code == 422
    assert "control character" in result.json()["error"]
    assert "private" not in result.text
