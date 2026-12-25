"""Bud model client: one billed run per active stretch of a task, an OpenAI/Azure switch and
gateway-equal accounting.

Every call reserves the worst case the managed-AI gateway would reserve (a conservative token
estimate of the input, and the full output limit) and settles the provider-reported cost
at the approved `codex` rates. Secrets never appear in errors or logs.
"""

import hashlib
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

import httpx

from aedrova_site import ai_provider, openrouter, request_size
from aedrova_site.bud_tasks import anthropic
from aedrova_site.gateway import cost, unfinished_cost
from aedrova_site.observability import emit
from aedrova_site.store import Denied

MAX_OUTPUT_TOKENS = 4000
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
MAX_RUNS_PER_TASK = 50
OPENAI_URL = "https://api.openai.com/v1/responses"
UNAVAILABLE = "The AI service is unavailable right now."
TASK_LIMIT = "This task reached its AI spending limit. Start a smaller task."
# A daily update near its cap answers in fewer tokens, but never fewer than this.
MIN_REPORT_OUTPUT_TOKENS = 1000
# A daily update answers in short turns, so several fit under its small cost cap.
MONITOR_OUTPUT_TOKENS = 1500


class TaskLimit(Denied):
    """This task's own spending cap is reached; nothing was sent."""


def workload(task):
    """Use the same quality policy for specialists, including delegated work."""
    if task.get("origin") == "monitor":
        return "Fast", "general"
    text = str(task.get("request") or "").casefold()
    if not text or text.strip(" .!?") in {"hi", "hello", "thanks", "status"}:
        return "Balanced", "general"
    if any(word in text for word in ("repository", "refactor", "migration", "codebase")):
        return "Flagship", "repository"
    if any(word in text for word in ("debug", "implement", "code", "test", "fix ")):
        return "Flagship", "engineering"
    return "Flagship", "research"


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

    def _runs(self, task):
        """Yield (request key, run or None) for this task's run keys, oldest attempt first.

        Keys are `task id:n` from 0 upward. Closed or expired runs are skipped (but still count
        toward the task's cost cap); the first unused key is where a new run is opened.
        """
        user, workspace = task["assigned_by"], task["workspace"]
        for attempt in range(MAX_RUNS_PER_TASK):
            key = f"{task['id']}:{attempt}"
            yield key, self.store.run_for_request(user, workspace, key)

    @staticmethod
    def _active(run):
        return run["state"] == "active" and run["expires"] > int(time.time())

    def _run(self, task):
        """The task's active run, opening a new one when none is active."""
        user, workspace = task["assigned_by"], task["workspace"]
        previous = []
        for key, run in self._runs(task):
            if run is not None and not self._active(run):
                previous.append(run["id"])
                continue
            if run is None:
                try:
                    self.store.create_run(
                        user,
                        workspace,
                        "codex",
                        key,
                        billing_workspace=task.get("billing_workspace") or None,
                    )
                except Denied:
                    # Another worker may have created it first; otherwise the denial stands.
                    if self.store.run_for_request(user, workspace, key) is None:
                        raise
                run = self.store.run_for_request(user, workspace, key)
                if not self._active(run):
                    previous.append(run["id"])
                    continue
            run["bud_id"] = task.get("dot") or ""
            return run, previous
        raise Denied("This task opened too many AI sessions. Start a fresh task.")

    def close(self, task):
        """End the task's active run, if any, so it stops holding build and concurrency slots."""
        for _, run in self._runs(task):
            if run is None:
                return
            if self._active(run):
                self.store.end_run(run["id"], task["assigned_by"])
                return

    def limit(self, task):
        """The task's spending cap in micro-USD.

        A daily update gets its own small cap; a delegated part gets half a task's limit, so a
        split cannot multiply the spend."""
        if task.get("origin") == "monitor":
            return self.config.bud_monitor_report_budget_microusd
        limit = self.config.bud_task_budget_microusd
        if task.get("parent_id"):
            limit //= 2
        return limit

    def respond(self, task, instructions, input_items, functions, *, seq=None):
        """One model call. The result also carries ``spend``: {spent, limit} for the task.

        Raises ``TaskLimit`` when the task's cap is reached. The ledger's typed refusals
        (``BudgetExhausted``, ``ShortOfBudget``) pass through unchanged. None of them sends
        anything."""
        plan = self.store.member_plan(
            task["workspace"], task["assigned_by"], task.get("billing_workspace") or None
        )
        routed = self.config.openrouter_enabled
        claude = plan == "free" and not routed
        if routed:
            tier, kind = workload(task)
            model = openrouter.select(
                self.config, self.store, task["workspace"], plan, tier=tier, task_kind=kind
            )
            url, headers, model_id = (
                openrouter.URL,
                openrouter.headers(self.config),
                model["router_id"],
            )
        elif claude:
            model = ai_provider.free_profile(self.config)
            model_id = model["id"]
            url = "https://api.anthropic.com/v1/messages"
            headers = {
                "x-api-key": self.config.anthropic_key,
                "anthropic-version": "2023-06-01",
                "Content-Type": "application/json",
            }
        else:
            if "codex" not in self.config.models:
                raise Denied("Bud AI is not configured yet. No model request was made.")
            model = self.config.models["codex"]
            url, headers, model_id = self._target()
        if routed:
            emit(
                "bud_ai_route",
                provider="openrouter",
                model=model_id,
                fallback_from=model.get("fallback_from"),
            )
        run, previous = self._run(task)
        runs = [*previous, run["id"]]
        self.store.rate_limit("inference:" + run["id"], limit=120)
        limits = self.store.run_limits(run)
        ceiling = MONITOR_OUTPUT_TOKENS if task.get("origin") == "monitor" else MAX_OUTPUT_TOKENS
        quality_effort = (
            model.get("build_reasoning_effort")
            if (routed or self.config.bud_model_provider == "openai")
            and task.get("origin") != "monitor"
            else None
        )
        if quality_effort:
            ceiling = min(16_384, model.get("max_output_tokens", 16_384))
        output = max(1, min(ceiling, int(limits["output_tokens"])))
        body = {
            "model": model_id,
            "instructions": instructions,
            "input": list(input_items),
            "tools": list(functions),
            "max_output_tokens": output,
            "stream": False,
            "store": False,
            # Stateless calls must carry reasoning forward between tool turns.
            "include": ["reasoning.encrypted_content"],
        }

        if self.config.bud_model_provider == "openai" and model.get("cache_write_rate"):
            body["prompt_cache_options"] = {"ttl": "30m"}
        input_rate = model.get("cache_write_rate", model["input_rate"])
        if quality_effort:
            body["reasoning"] = {"effort": quality_effort}

        output_key = "max_output_tokens"
        if claude:
            output_key = "max_tokens"
            input_rate = model["cache_long_write_rate"]
            body = {
                "model": model_id,
                "system": instructions,
                "max_tokens": output,
                "messages": anthropic.messages(input_items),
                "service_tier": "standard_only",
                "tools": [
                    {
                        "name": tool["name"],
                        "description": tool["description"],
                        "input_schema": tool["parameters"],
                    }
                    for tool in functions
                ],
            }

        if routed:
            body = openrouter.payload(model, body, quality_effort)

        def priced():
            encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
            amount = math.ceil(
                (input_tokens * input_rate + body[output_key] * model["output_rate"]) / 1_000_000
            )
            return encoded, amount

        input_tokens = request_size.estimate(body)
        largest = request_size.ceiling(body)
        if routed:
            model = openrouter.bounded_rates(model, input_tokens)
            input_rate = model["cache_write_rate"]
            if largest + output > model["max_input_tokens"]:
                raise Denied("This conversation exceeds the model context window.")
        encoded, amount = priced()
        window = model.get("max_input_tokens", 200_000)
        if input_tokens > min(window, limits["input_tokens"]) or largest > window:
            raise Denied(
                "This task's conversation is too long for the model. Start a smaller task."
            )
        limit = self.limit(task)
        spent = self.store.run_spend(runs)
        if spent + amount > limit and (routed or quality_effort or task.get("origin") == "monitor"):
            # Fit the available budget before reserving the call.
            room = (limit - spent) * 1_000_000 - input_tokens * input_rate
            fits = room // model["output_rate"] if room > 0 else 0
            if fits >= MIN_REPORT_OUTPUT_TOKENS:
                body[output_key] = min(output, int(fits))
                encoded, amount = priced()
        if spent + amount > limit:
            raise TaskLimit(TASK_LIMIT)
        if seq is None:
            # Each call on the run gets a fresh fingerprint, so a retry after a failure is a
            # new, honestly billed request rather than a refused replay.
            seq = self.store.run_calls(run["id"])
        fingerprint = b"bud:" + str(seq).encode() + b":" + encoded
        identifier, cached = self.store.reserve(
            run, hashlib.sha256(fingerprint).hexdigest(), amount, {**model, "id": model_id}
        )
        if cached is not None:
            try:
                result = _parse(json.loads(cached))
            except (ValueError, TypeError, RecursionError) as error:
                raise Denied(UNAVAILABLE) from error
        else:
            result = self._call(identifier, url, headers, encoded, model, claude=claude)
        result["spend"] = {"spent": self.store.run_spend(runs), "limit": limit}
        return result

    def _fetch(self, url, headers, encoded):
        with httpx.Client(
            timeout=httpx.Timeout(self.config.provider_deadline_seconds, connect=15),
            follow_redirects=False,
            transport=self.transport or httpx.HTTPTransport(retries=1),
        ) as client:
            with client.stream("POST", url, headers=headers, content=encoded) as response:
                if response.status_code != 200:
                    return response.status_code, b""
                raw = bytearray()
                for chunk in response.iter_bytes():
                    raw.extend(chunk)
                    if len(raw) > MAX_RESPONSE_BYTES:
                        raise ValueError("Provider response too large.")
                return 200, bytes(raw)

    def _call(self, identifier, url, headers, encoded, model, *, claude=False):
        provider = (
            "openrouter"
            if model.get("router_id")
            else ("anthropic" if claude else self.config.bud_model_provider)
        )
        started = time.monotonic()
        settled = False
        try:
            # The whole call, including a slow body, must finish inside the provider deadline.
            pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bud-model")
            try:
                status, raw = pool.submit(self._fetch, url, headers, encoded).result(
                    timeout=self.config.provider_deadline_seconds
                )
            except (httpx.ConnectError, httpx.ConnectTimeout) as error:
                # Never reached the provider, so nothing was billed upstream.
                self._fail(identifier, 0, provider)
                settled = True
                raise Denied(UNAVAILABLE) from error
            finally:
                pool.shutdown(wait=False, cancel_futures=True)
            if status != 200:
                self._fail(identifier, 0, provider, status=status)
                settled = True
                if model.get("router_id"):
                    openrouter.unavailable(self.store, model, status)
                raise Denied(UNAVAILABLE)
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("Invalid provider response.")
            openrouter.check_identity(payload, model)
            if claude:
                payload = anthropic.normalise(payload)
                raw = json.dumps(payload).encode()
            usage = payload.get("usage") or {}
            if not isinstance(usage, dict):
                raise ValueError("Invalid provider usage.")
            complete = not payload.get("error") and payload.get("status") == "completed"
            result = _parse(payload) if complete else None
            if complete:
                actual = cost(usage, model)
            elif payload.get("status") == "incomplete" and not payload.get("error"):
                actual = unfinished_cost(usage, model)
            else:
                actual = None
            self.store.settle(
                identifier,
                actual,
                raw if complete else None,
                usage,
            )
            settled = True
            emit(
                "bud_ai_settled",
                provider=provider,
                model=model["id"],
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
        except Denied:
            raise
        except (
            FutureTimeout,
            KeyError,
            httpx.HTTPError,
            ValueError,
            TypeError,
            RecursionError,
        ) as error:
            # Sent and uncertain: the provider may have billed, so keep the full reservation.
            raise Denied(UNAVAILABLE) from error
        finally:
            if not settled:
                self._fail(identifier, None, provider)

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
            content = item.get("content") or []
            if not isinstance(content, list):
                raise ValueError("Invalid message content.")
            for part in content:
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
