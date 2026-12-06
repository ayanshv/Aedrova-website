"""Bud model client: one billed run per active stretch of a task, an OpenAI/Azure switch and
gateway-equal accounting.

Every call reserves the worst case the managed-AI gateway would reserve (encoded request size
plus 8 KiB as the input bound, and the full output limit) and settles the provider-reported
cost at the approved `codex` rates. Secrets never appear in errors or logs.
"""

import hashlib
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout

import httpx

from aedrova_site.gateway import cost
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
# Refusals that mean the team's AI budget or allowance is used up (from Store.create_run,
# Store.reserve and the budgets module), as opposed to a transient or configuration problem.
TEAM_LIMITS = (
    "Your workspace's included AI allowance has been used",
    "Free AI allowance reached",
    "Not enough included AI remains",
    "Shared five-hour AI capacity reached",
    "Weekly AI allowance reached",
    "Monthly AI budget reached",
    "Monthly AI request limit reached",
)


class TaskLimit(Denied):
    """This task's own spending cap is reached; nothing was sent."""


class OutOfBudget(Denied):
    """The team's AI budget or allowance is used up; nothing was sent."""


def _team_limit(error):
    """Raise ``OutOfBudget`` for a refusal that means the team's AI budget is used up."""
    if not isinstance(error, OutOfBudget) and str(error).startswith(TEAM_LIMITS):
        raise OutOfBudget(str(error)) from error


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

        Raises ``TaskLimit`` when the task's cap is reached and ``OutOfBudget`` when the team's
        AI budget is used up; neither sends anything."""
        if "codex" not in self.config.models:
            raise Denied("Bud AI is not configured yet. No model request was made.")
        model = self.config.models["codex"]
        url, headers, model_id = self._target()
        try:
            run, previous = self._run(task)
        except Denied as error:
            _team_limit(error)
            raise
        runs = [*previous, run["id"]]
        self.store.rate_limit("inference:" + run["id"], limit=120)
        limits = self.store.run_limits(run)
        output = max(1, min(MAX_OUTPUT_TOKENS, int(limits["output_tokens"])))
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

        def priced():
            encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
            input_bound = len(encoded) + 8192
            amount = math.ceil(
                (
                    input_bound * model["input_rate"]
                    + body["max_output_tokens"] * model["output_rate"]
                )
                / 1_000_000
            )
            return encoded, input_bound, amount

        encoded, input_bound, amount = priced()
        if input_bound > min(model.get("max_input_tokens", 200_000), limits["input_tokens"]):
            raise Denied(
                "This task's conversation is too long for the model. Start a smaller task."
            )
        limit = self.limit(task)
        spent = self.store.run_spend(runs)
        if spent + amount > limit and task.get("origin") == "monitor":
            # A daily update near its cap writes a shorter answer instead of none.
            room = (limit - spent) * 1_000_000 - input_bound * model["input_rate"]
            fits = room // model["output_rate"] if room > 0 else 0
            if fits >= MIN_REPORT_OUTPUT_TOKENS:
                body["max_output_tokens"] = min(output, int(fits))
                encoded, input_bound, amount = priced()
        if spent + amount > limit:
            raise TaskLimit(TASK_LIMIT)
        if seq is None:
            # Each call on the run gets a fresh fingerprint, so a retry after a failure is a
            # new, honestly billed request rather than a refused replay.
            seq = self.store.run_calls(run["id"])
        fingerprint = b"bud:" + str(seq).encode() + b":" + encoded
        try:
            identifier, cached = self.store.reserve(
                run, hashlib.sha256(fingerprint).hexdigest(), amount, {**model, "id": model_id}
            )
        except Denied as error:
            _team_limit(error)
            raise
        if cached is not None:
            try:
                result = _parse(json.loads(cached))
            except (ValueError, TypeError, RecursionError) as error:
                raise Denied(UNAVAILABLE) from error
        else:
            result = self._call(identifier, url, headers, encoded, model)
        result["spend"] = {"spent": self.store.run_spend(runs), "limit": limit}
        return result

    def _fetch(self, url, headers, encoded):
        with httpx.Client(
            timeout=httpx.Timeout(180, connect=15),
            follow_redirects=False,
            transport=self.transport,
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

    def _call(self, identifier, url, headers, encoded, model):
        provider = self.config.bud_model_provider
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
                raise Denied(UNAVAILABLE)
            payload = json.loads(raw)
            if not isinstance(payload, dict):
                raise ValueError("Invalid provider response.")
            usage = payload.get("usage") or {}
            if not isinstance(usage, dict):
                raise ValueError("Invalid provider usage.")
            complete = not payload.get("error") and payload.get("status") == "completed"
            result = _parse(payload) if complete else None
            self.store.settle(
                identifier,
                cost(usage, model) if complete else None,
                raw if complete else None,
                usage,
            )
            settled = True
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
        except Denied:
            raise
        except (
            FutureTimeout,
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
