# ruff: noqa: F811
"""Included AI on Azure OpenAI: the same gateway, research and translations, one switch.

Deterministic HTTP only: no live Azure or OpenAI requests and no provider spend.
"""

import json

import pytest
from test_access_gateway import MODELS, begin, client, upstream  # noqa: F401
from test_bud_oauth import system  # noqa: F401
from test_dots import system as dot_system  # noqa: F401
from test_research import setup as research_setup
from test_translations import translator

from aedrova_site import ai_provider
from aedrova_site.config import Config
from aedrova_site.research import MODEL

ENDPOINT = "https://aedrova-ai.openai.azure.com"
AZURE_KEY = "azure-fixture-private-key"


def use_azure(config, **deployments):
    config.ai_provider = "azure"
    config.azure_openai_endpoint = ENDPOINT + "/"
    config.azure_openai_key = AZURE_KEY
    config.azure_openai_deployments = deployments
    config.openai_key = ""  # the old key may already be revoked


def test_azure_needs_an_https_resource_endpoint_and_a_key():
    with pytest.raises(ValueError, match="Azure"):
        Config(ai_provider="azure").validate()
    with pytest.raises(ValueError, match="Azure"):
        Config(
            ai_provider="azure",
            azure_openai_endpoint="http://aedrova-ai.openai.azure.com",
            azure_openai_key=AZURE_KEY,
        ).validate()
    with pytest.raises(ValueError, match="Azure"):
        Config(
            ai_provider="azure",
            azure_openai_endpoint=ENDPOINT + "/openai/v1",
            azure_openai_key=AZURE_KEY,
        ).validate()
    with pytest.raises(ValueError, match="provider"):
        Config(ai_provider="other").validate()


def test_managed_ai_on_azure_does_not_need_the_openai_key():
    Config(
        gateway_enabled=True,
        models={"codex": MODELS["codex"]},
        ai_provider="azure",
        azure_openai_endpoint=ENDPOINT,
        azure_openai_key=AZURE_KEY,
    ).validate()
    with pytest.raises(ValueError, match="API key"):
        Config(gateway_enabled=True, models={"codex": MODELS["codex"]}).validate()


def test_deployments_load_from_json(monkeypatch):
    monkeypatch.setenv("AEDROVA_AZURE_OPENAI_DEPLOYMENTS", '{"gpt-5.3-codex": "codex-prod"}')
    loaded = Config.load()
    assert loaded.azure_openai_deployments == {"gpt-5.3-codex": "codex-prod"}


def test_a_missing_key_is_never_found_in_text():
    config = Config()
    use_azure(config)
    assert not ai_provider.leaked(config, "a normal answer")
    assert ai_provider.leaked(config, "oops " + AZURE_KEY)
    config.azure_openai_key = ""
    assert not ai_provider.leaked(config, "a normal answer")


def test_gateway_sends_codex_to_the_azure_deployment_with_its_key(client, monkeypatch):
    use_azure(client.app.state.config, **{MODELS["codex"]["id"]: "codex-prod"})
    access = begin(client)
    data = (
        b"data: "
        b'{"type":"response.completed","response":{"usage":{"input_tokens":100,'
        b'"output_tokens":10}}}\n\n'
    )
    requests = upstream(monkeypatch, data)
    response = client.post(
        "/gateway/codex/v1/responses",
        json={"model": "anything", "stream": True, "input": "hello"},
        headers={"Authorization": "Bearer " + access["token"]},
    )
    assert response.content == data
    url, sent = requests[0]
    assert url == ENDPOINT + "/openai/v1/responses"
    assert sent["headers"]["api-key"] == AZURE_KEY
    assert "Authorization" not in sent["headers"]
    assert json.loads(sent["content"])["model"] == "codex-prod"
    assert client.app.state.store.balance("space-a")["spent"] > 0


def test_gateway_compaction_goes_to_azure_too(client, monkeypatch):
    use_azure(client.app.state.config)
    access = begin(client)
    requests = upstream(monkeypatch, b'{"usage":{"input_tokens":10,"output_tokens":5}}')
    client.post(
        "/gateway/codex/v1/responses/compact",
        json={"input": "hello"},
        headers={"Authorization": "Bearer " + access["token"]},
    )
    assert requests[0][0] == ENDPOINT + "/openai/v1/responses/compact"


def counting(monkeypatch, status):
    """Azure answers the count with `status`; generation then answers normally."""
    calls = []

    class Stream:
        def __init__(self, url):
            self.counting = url.endswith("/input_tokens")
            self.status_code = status if self.counting else 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def aiter_bytes(self):
            yield json.dumps({"usage": {"input_tokens": 1000, "output_tokens": 1}}).encode()

    class Provider:
        def __init__(self, **kwargs):
            assert kwargs["follow_redirects"] is False

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        def stream(self, method, url, **kwargs):
            calls.append(url)
            return Stream(url)

    monkeypatch.setattr("aedrova_site.gateway.httpx.AsyncClient", Provider)
    return calls


def test_azure_without_token_counting_uses_a_cautious_estimate(client, monkeypatch):
    use_azure(client.app.state.config)
    access = begin(client)
    calls = counting(monkeypatch, 404)
    response = client.post(
        "/gateway/codex/v1/responses",
        json={"input": "x" * 200000},
        headers={"Authorization": "Bearer " + access["token"]},
    )
    assert response.status_code == 200, response.text
    assert calls == [
        ENDPOINT + "/openai/v1/responses/input_tokens",
        ENDPOINT + "/openai/v1/responses",
    ]


def test_azure_count_failures_other_than_unsupported_still_fail_closed(client, monkeypatch):
    use_azure(client.app.state.config)
    access = begin(client)
    calls = counting(monkeypatch, 429)
    response = client.post(
        "/gateway/codex/v1/responses",
        json={"input": "x" * 200000},
        headers={"Authorization": "Bearer " + access["token"]},
    )
    assert response.status_code == 403
    assert len(calls) == 1
    balance = client.app.state.store.balance("space-a")
    assert balance["reserved"] == balance["spent"] == 0


def test_research_runs_on_azure(system):
    oauth = system[0]
    use_azure(oauth.config)
    service, dot, _, tool, seen = research_setup(system)
    use_azure(oauth.config)  # the shared setup sets the OpenAI key; Azure is the choice here
    result = service.execute("session", dot["workspace_id"], dot["id"], tool)
    assert result["records"]["sources"][0]["url"] == "https://example.com/report"
    assert seen[0].url == ENDPOINT + "/openai/v1/responses"
    assert seen[0].headers["api-key"] == AZURE_KEY
    assert "authorization" not in seen[0].headers
    # With no deployment map, the Azure deployment is named like the model.
    assert json.loads(seen[0].content)["model"] == MODEL["id"]


def test_translations_run_on_azure(dot_system):
    service, workspace, user, seen = translator(dot_system)
    use_azure(service.config)
    result = service.translate("session", workspace, user, "hi", ["Hello"])
    assert result["texts"] == ["नमस्ते"]
    assert seen[0].url == ENDPOINT + "/openai/v1/responses"
    assert seen[0].headers["api-key"] == AZURE_KEY
