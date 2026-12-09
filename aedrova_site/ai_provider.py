"""Where included AI sends OpenAI-model requests: OpenAI directly, or Azure OpenAI.

`AEDROVA_AI_PROVIDER` chooses for the managed coding gateway, live research and
translations. Bud tasks keep their own `AEDROVA_BUD_MODEL_PROVIDER` switch. Both use the
same Azure endpoint and server-only key.

On Azure, the request's `model` names a deployment. By default each deployment is named
exactly like the model it serves; `AEDROVA_AZURE_OPENAI_DEPLOYMENTS` (JSON, model id to
deployment name) covers any that are named differently.
"""

from urllib.parse import urlparse

OPENAI_RESPONSES = "https://api.openai.com/v1/responses"


def azure(config):
    return config.ai_provider == "azure"


def key(config):
    """The server-only key for the chosen provider; empty when it is not configured."""
    return config.azure_openai_key if azure(config) else config.openai_key


def responses_url(config, suffix=""):
    """The Responses endpoint, with an optional suffix such as `/input_tokens`."""
    if azure(config):
        return config.azure_openai_endpoint.rstrip("/") + "/openai/v1/responses" + suffix
    return OPENAI_RESPONSES + suffix


def headers(config):
    if azure(config):
        return {"api-key": config.azure_openai_key, "Content-Type": "application/json"}
    return {"Authorization": "Bearer " + config.openai_key, "Content-Type": "application/json"}


def model(config, model_id):
    """The name the provider expects for this model: the Azure deployment, or the model id."""
    if azure(config):
        return config.azure_openai_deployments.get(model_id, model_id)
    return model_id


def valid_azure_endpoint(endpoint):
    """An Azure OpenAI resource URL: HTTPS, a host, and nothing else."""
    parsed = urlparse(endpoint)
    return bool(
        parsed.scheme == "https"
        and parsed.hostname
        and not parsed.username
        and not parsed.password
        and not parsed.query
        and not parsed.fragment
        and parsed.path in {"", "/"}
    )


def leaked(config, text):
    """True when the provider key appears in text that would reach a person."""
    secret = key(config)
    return bool(secret) and secret in text
