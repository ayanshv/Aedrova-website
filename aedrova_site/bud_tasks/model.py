"""Bud model client: one billed run per task, an OpenAI/Azure switch and gateway-equal accounting.

Every call reserves the worst case the managed-AI gateway would reserve (encoded request size
plus 8 KiB as the input bound, and the full output limit) and settles the provider-reported
cost at the approved `codex` rates. Secrets never appear in errors or logs.
"""

import hashlib
import json
import math
import time

import httpx

from aedrova_site.gateway import cost
from aedrova_site.observability import emit
from aedrova_site.store import Denied

MAX_OUTPUT_TOKENS = 4000
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
OPENAI_URL = "https://api.openai.com/v1/responses"
UNAVAILABLE = "The AI service is unavailable right now."


class BudModel:
    def __init__(self, config, store, *, transport=None):
        self.config, self.store, self.transport = config, store, transport

    def _target(self):
        """Return (url, headers, model id) for the configured provider."""
        if self.config.bud_model_provider == "azure":
            endpoint = self.config.azure_openai_endpoint.rstrip("/")
            key = self.config.azure_openai_key
            if not (endpoint and key and self.config.azure_openai_deployment):
                raise Denied("Bud AI is not configured yet. No model request was made.")
            headers = {"api-key": key, "Content-Type": "application/json"}
            return endpoint + "/openai/v1/responses", headers, self.config.azure_openai_deployment
        key = self.config.openai_key
        if not key:
            raise Denied("Bud AI is not configured yet. No model request was made.")
        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
        return OPENAI_URL, headers, self.config.models["codex"]["id"]

    def _run(self, task):
        """One run per task (request key = task id), reused across turns."""
        user, workspace = task["assigned_by"], task["workspace"]
        run = self.store.run_for_request(user, workspace, task["id"])
        if run is None:
            try:
                self.store.create_run(
                    user,
                    workspace,
                    "codex",
                    task["id"],
                    billing_workspace=task.get("billing_workspace") or None,
                )
            except Denied:
                # Another worker may have created it first; otherwise the denial stands.
                if self.store.run_for_request(user, workspace, task["id"]) is None:
                    raise
            run = self.store.run_for_request(user, workspace, task["id"])
        run["bud_id"] = task.get("dot") or ""
        return run

    def respond(self, task, instructions, input_items, functions):
        if "codex" not in self.config.models:
            raise Denied("Bud AI is not configured yet. No model request was made.")
        model = self.config.models["codex"]
        url, headers, model_id = self._target()
        run = self._run(task)
        self.store.rate_limit("inference:" + run["id"], limit=120)
        if self.store.run_spend(run["id"]) >= self.config.bud_task_budget_microusd:
            raise Denied("This task reached its AI spending limit. Start a smaller task.")

        body = {
            "model": model_id,
            "instructions": instructions,
            "input": list(input_items),
            "tools": list(functions),
            "max_output_tokens": MAX_OUTPUT_TOKENS,
            "stream": False,
            "store": False,
            # Stateless calls must carry reasoning forward between tool turns.
            "include": ["reasoning.encrypted_content"],
        }
        encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
        input_bound = len(encoded) + 8192
        limits = self.store.run_limits(run)
        if input_bound > min(model.get("max_input_tokens", 200_000), limits["input_tokens"]):
            raise Denied(
                "This task's conversation is too long for the model. Start a smaller task."
            )
        amount = math.ceil(
            (input_bound * model["input_rate"] + MAX_OUTPUT_TOKENS * model["output_rate"])
            / 1_000_000
        )
        rates = {**model, "id": model_id}
        identifier, cached = self.store.reserve(
            run, hashlib.sha256(b"bud:" + encoded).hexdigest(), amount, rates
        )
        if cached is not None:
            try:
                return _parse(json.loads(cached))
            except (ValueError, RecursionError) as error:
                raise Denied(UNAVAILABLE) from error
        return self._call(identifier, url, headers, encoded, model)

    def _call(self, identifier, url, headers, encoded, model):
        provider = self.config.bud_model_provider
        started = time.monotonic()
        try:
            with httpx.Client(
                timeout=httpx.Timeout(180, connect=15),
                follow_redirects=False,
                transport=self.transport,
            ) as client:
                response = client.post(url, headers=headers, content=encoded)
        except (httpx.ConnectError, httpx.ConnectTimeout) as error:
            # Never reached the provider, so nothing was billed upstream.
            self._fail(identifier, 0, provider)
            raise Denied(UNAVAILABLE) from error
        except httpx.HTTPError as error:
            # The provider may have run the request: keep the full reservation, like the gateway.
            self._fail(identifier, None, provider)
            raise Denied(UNAVAILABLE) from error
        if response.status_code != 200:
            self._fail(identifier, 0, provider, status=response.status_code)
            raise Denied(UNAVAILABLE)
        raw = response.content
        try:
            if len(raw) > MAX_RESPONSE_BYTES:
                raise ValueError("Provider response too large.")
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("Invalid provider response.")
            usage = payload.get("usage") or {}
            if not isinstance(usage, dict):
                raise ValueError("Invalid provider usage.")
            complete = not payload.get("error") and payload.get("status") == "completed"
            result = _parse(payload) if complete else None
        except (ValueError, RecursionError) as error:
            self._fail(identifier, None, provider)
            raise Denied(UNAVAILABLE) from error
        self.store.settle(
            identifier,
            cost(usage, model) if complete else None,
            raw if complete else None,
            usage,
        )
        emit(
            "bud_ai_settled",
            provider=provider,
            complete=complete,
            input_tokens=usage.get("input_tokens")
            if type(usage.get("input_tokens")) is int
            else None,
            output_tokens=usage.get("output_tokens")
            if type(usage.get("output_tokens")) is int
            else None,
            duration_ms=round((time.monotonic() - started) * 1000, 2),
        )
        if result is None:
            raise Denied(UNAVAILABLE)
        return result

    def _fail(self, identifier, actual, provider, **fields):
        self.store.settle(identifier, actual)
        emit("bud_ai_failed", provider=provider, charged_reservation=actual is None, **fields)


def _parse(payload):
    output = payload.get("output")
    if not isinstance(output, list) or any(not isinstance(item, dict) for item in output):
        raise ValueError("Invalid provider output.")
    text = []
    for item in output:
        if item.get("type") == "message":
            for part in item.get("content") or []:
                if isinstance(part, dict) and part.get("type") == "output_text":
                    text.append(str(part.get("text", "")))
        elif item.get("type") == "function_call":
            if not all(isinstance(item.get(key), str) for key in ("call_id", "name", "arguments")):
                raise ValueError("Invalid function call.")
    usage = payload.get("usage")
    return {
        "output_items": output,
        "text": "".join(text),
        "usage": usage if isinstance(usage, dict) else {},
    }
