"""Provider protocol proxy with atomic reservations and conservative uncertain accounting."""

import asyncio
import base64
import hashlib
import json
import math
import time
from contextlib import nullcontext

import httpx
from fastapi import Request
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response, StreamingResponse

from aedrova_site import ai_provider, known_input, openrouter, request_size
from aedrova_site.observability import emit
from aedrova_site.store import Denied, account_billing_key


def cost(usage, model):
    if model.get("router_id"):
        return openrouter.charge(usage)
    if not isinstance(usage, dict):
        return None
    inputs = usage.get("input_tokens")
    outputs = usage.get("output_tokens")
    if type(inputs) is not int or type(outputs) is not int or inputs < 0 or outputs < 0:
        return None

    details = usage.get("input_tokens_details") or {}
    if not isinstance(details, dict):
        return None
    cached = details.get("cached_tokens", 0)
    if "cache_write_tokens" in details:
        writes = details["cache_write_tokens"]
        breakdown = details.get("cache_write_tokens_details", {})
        if (
            not isinstance(breakdown, dict)
            or any(type(value) is not int or value < 0 for value in (cached, writes))
            or cached + writes > inputs
            or "cache_write_rate" not in model
        ):
            return None
        long_writes = breakdown.get("ttl_12h_tokens", 0)
        short_writes = breakdown.get("ttl_30m_tokens", writes)
        if any(type(value) is not int or value < 0 for value in (long_writes, short_writes)):
            return None
        if short_writes + long_writes != writes:
            return None
        return math.ceil(
            (
                (inputs - cached - writes) * model["input_rate"]
                + cached * model.get("cache_read_rate", model["input_rate"])
                + short_writes * model["cache_write_rate"]
                + long_writes * model["cache_long_write_rate"]
                + outputs * model["output_rate"]
            )
            / 1_000_000
        )
    writes = usage.get("cache_creation_input_tokens", 0)
    reads = usage.get("cache_read_input_tokens", 0)
    if (
        any(type(value) is not int or value < 0 for value in (writes, reads, cached))
        or cached > inputs
    ):
        return None
    creation = usage.get("cache_creation") or {}
    if not isinstance(creation, dict):
        return None
    long_writes = creation.get("ephemeral_1h_input_tokens", 0)
    if type(long_writes) is not int or long_writes < 0 or long_writes > writes:
        return None
    return math.ceil(
        (
            (inputs - cached) * model["input_rate"]
            + outputs * model["output_rate"]
            + (cached + reads) * model.get("cache_read_rate", model["input_rate"])
            + (writes - long_writes) * model.get("cache_write_rate", model["input_rate"] * 2)
            + long_writes * model.get("cache_long_write_rate", model["input_rate"] * 2)
        )
        / 1_000_000
    )


WEB_SEARCH_CALLS = 5
WEB_SEARCH_MICROUSD = 10_000  # OpenAI bills hosted web search per call, outside token rates.


def searches(result, streaming):
    """Completed hosted web searches in a provider response, never more than the cap."""
    count = 0
    try:
        if streaming:
            for line in bytes(result).decode("utf-8", errors="replace").splitlines():
                if line.startswith("data: ") and '"web_search_call"' in line:
                    event = json.loads(line[6:])
                    item = event.get("item") if isinstance(event, dict) else None
                    if (
                        event.get("type") == "response.output_item.done"
                        and isinstance(item, dict)
                        and item.get("type") == "web_search_call"
                    ):
                        count += 1
        else:
            output = json.loads(result).get("output", [])
            count = sum(
                1 for item in output if isinstance(item, dict) and item["type"] == "web_search_call"
            )
    except (ValueError, KeyError, AttributeError, TypeError):
        return WEB_SEARCH_CALLS
    return min(count, WEB_SEARCH_CALLS)


def unfinished_cost(usage, model):
    """The reported cost of a reply that was cut off, or None to keep the full hold.

    A cut-off reply normally reports final usage. A zero is treated as missing: input was sent,
    so something was billed.
    """
    return cost(usage, model) or None


def usage_from_events(data, provider):
    """A stream's usage and how it ended: "completed", "incomplete" (cut off) or "" (unknown)."""
    usage, ended = {}, ""
    for line in data.decode("utf-8", errors="replace").splitlines():
        if not line.startswith("data: "):
            continue
        try:
            event = json.loads(line[6:])
        except ValueError:
            continue
        if not isinstance(event, dict):
            raise ValueError("Invalid provider event.")
        kind = event.get("type")
        if provider == "codex" and kind in ("response.completed", "response.incomplete"):
            response = event.get("response", {})
            if not isinstance(response, dict):
                raise ValueError("Invalid provider completion.")
            usage, ended = response.get("usage") or {}, kind.removeprefix("response.")
        elif provider == "claude_code":
            if kind == "message_start":
                message = event.get("message", {})
                update = message.get("usage", {}) if isinstance(message, dict) else None
                if not isinstance(update, dict):
                    raise ValueError("Invalid provider usage.")
                usage.update(update)
            elif kind == "message_delta":
                update = event.get("usage", {})
                if not isinstance(update, dict):
                    raise ValueError("Invalid provider usage.")
                usage.update(update)
            elif kind == "message_stop":
                ended = "completed"
    return usage, ended


def requested_effort(body):
    reasoning = body.get("reasoning")
    return reasoning.get("effort") if isinstance(reasoning, dict) else None


async def together(*steps):
    """Await steps at once; raise the first failure in argument order once all have ended."""
    results = await asyncio.gather(*steps, return_exceptions=True)
    for result in results:
        if isinstance(result, BaseException):
            raise result
    return results


_upstream = {}
_REAL_ASYNC_CLIENT = httpx.AsyncClient


def upstream_client(config):
    """One pooled client per event loop, so each model request reuses an open connection to
    the provider instead of paying a fresh TCP and TLS handshake before the first token."""
    loop = asyncio.get_running_loop()
    client = _upstream.get(loop)
    if client is None or client.is_closed:
        for stale in [key for key in _upstream if key.is_closed()]:
            _upstream.pop(stale, None)
        client = _upstream[loop] = httpx.AsyncClient(
            timeout=httpx.Timeout(config.provider_deadline_seconds, connect=15),
            follow_redirects=False,
            transport=httpx.AsyncHTTPTransport(retries=1),
            limits=httpx.Limits(max_keepalive_connections=20, keepalive_expiry=60),
        )
    return client


async def authorize_run(request: Request, provider, config, store, identity):
    if not config.gateway_enabled or provider not in (
        {"codex"} if config.openrouter_enabled else config.models
    ):
        raise Denied("Managed AI is not configured yet. No provider usage was started.")
    token = request.headers.get("authorization", "").removeprefix("Bearer ") or request.headers.get(
        "x-api-key", ""
    )
    # Every model request repeats these checks, so independent reads run together. Each
    # check still runs and still refuses on its own; failures are raised in the order the
    # checks were written, so the reason given never depends on timing.
    run, session = await together(
        asyncio.to_thread(store.run, token), asyncio.to_thread(store.session, token)
    )
    if not config.managed_ai_for(run["workspace"]):
        raise Denied("This workspace does not have managed AI access.")
    if run["provider"] != provider:
        raise Denied("This build token cannot access that provider.")

    async def member():
        development = await asyncio.to_thread(store.development_workspace, run["workspace"])
        user = await asyncio.to_thread(
            identity.require,
            session["access_token"],
            run["workspace"],
            billing=development,
        )
        if user["id"] != run["user_id"]:
            raise Denied("Build account changed.")
        context = await asyncio.to_thread(
            identity.billing_context, session["access_token"], run["workspace"], user=user
        )
        return user, context

    async def routes():
        if not config.openrouter_enabled:
            return None
        return await asyncio.to_thread(openrouter.profiles, config, store, run["workspace"])

    (user, context), rows = await together(member(), routes())
    if not config.managed_ai_for(context["billing_workspace"]):
        raise Denied("AI pilot access requires an independent workspace.")
    plan, _, run["limits"] = await together(
        asyncio.to_thread(
            store.member_plan, run["workspace"], user["id"], context["billing_workspace"]
        ),
        asyncio.to_thread(store.rate_limit, "inference:" + run["id"], limit=120),
        asyncio.to_thread(store.run_limits, run),
    )
    if bool(session.get("router")) != config.openrouter_enabled:
        raise Denied("Model configuration changed. Start a fresh run.")
    if config.openrouter_enabled:
        route = rows.get(session.get("model"))
        if (
            not route
            or plan not in ("monthly", "annual", "free")
            or (plan == "free" and route["router_id"] != openrouter.HAIKU)
        ):
            raise Denied("This model is no longer allowed. Start a fresh run.")
        run["route"] = route
        run["effort"] = session.get("effort")
    elif plan == "free" and (
        provider != "claude_code" or session.get("model") != ai_provider.free_profile(config)["id"]
    ):
        raise Denied("Your plan changed. Start a new request with Aedrova Auto.")
    if run.get("billing_workspace") == account_billing_key(user["id"]):
        run["workspace_billing_root"] = context["billing_workspace"]
    else:
        run["billing_workspace"] = context["billing_workspace"]
    run["workflow"] = session.get("workflow")
    run["task_kind"] = session.get("task_kind")
    run["session_model"] = session.get("model")
    return run


async def counted_input(body, provider, headers, config):
    """Count large CLI harnesses at the fixed provider endpoint; fail closed."""
    if provider == "codex":
        url = ai_provider.responses_url(config, "/input_tokens")
        fields = {"model", "input", "instructions", "tools", "text", "tool_choice"}
    else:
        url = "https://api.anthropic.com/v1/messages/count_tokens"
        fields = {"model", "messages", "system", "tools", "thinking", "tool_choice"}
    payload = json.dumps({k: v for k, v in body.items() if k in fields}).encode()
    try:
        async with (
            asyncio.timeout(12),
            httpx.AsyncClient(
                timeout=httpx.Timeout(10, connect=5), follow_redirects=False
            ) as client,
        ):
            async with client.stream("POST", url, headers=headers, content=payload) as response:
                if (
                    response.status_code == 404
                    and provider == "codex"
                    and ai_provider.azure(config)
                ):
                    # Azure does not offer token counting on every deployment. Bound the
                    # request instead: JSON averages well over 3 bytes a token, so this
                    # over-counts, which keeps the context check and reservation safe.
                    return math.ceil(len(payload) / 3) + 1024
                if response.status_code != 200:
                    raise ValueError("Token count rejected")
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 4096:
                        raise ValueError("Token count too large")
        result = json.loads(data)
        count = result.get("input_tokens") if isinstance(result, dict) else None
        if type(count) is not int or not 0 <= count <= 8 * 1024 * 1024:
            raise ValueError("Invalid token count")

        return math.ceil(count * 1.1) + 1024
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        raise Denied("Could not verify this model request's size. Retry in a moment.") from exc


async def inference(request: Request, provider, config, store, identity, *, compact=False):
    received = time.monotonic()
    run = await authorize_run(request, provider, config, store, identity)
    limits = run["limits"]
    raw = await request.body()
    if len(raw) > 8 * 1024 * 1024:
        raise Denied("Model request exceeds the 8 MiB limit.")
    try:
        body = json.loads(raw)
        if not isinstance(body, dict):
            raise ValueError()
    except (ValueError, RecursionError) as exc:
        raise Denied("Invalid model request.") from exc
    if not isinstance(body.get("tools", []), list) or any(
        not isinstance(tool, dict)
        or (tool.get("type") is not None and not isinstance(tool.get("type"), str))
        for tool in body.get("tools", [])
    ):
        raise Denied("Invalid tool definitions.")

    route = run.get("route") or {}

    def screenshot(item):
        if not route.get("screenshots") or run.get("workflow") != "build":
            return False
        if set(item) - {"type", "image_url", "detail"} or item.get("detail", "auto") not in (
            "auto",
            "high",
            "low",
        ):
            return False
        data = item.get("image_url")
        prefix = "data:image/png;base64,"
        if not isinstance(data, str) or not data.startswith(prefix) or len(data) > 2_000_000:
            return False
        try:
            raw = base64.b64decode(data[len(prefix) :], validate=True)
        except ValueError:
            return False
        return (
            raw.startswith(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
            and raw.endswith(b"IEND\xaeB`\x82")
            and all(0 < int.from_bytes(raw[i : i + 4], "big") <= 4096 for i in (16, 20))
        )

    def remote_content(value):
        stack = [(value, 0)]
        visited = 0
        while stack:
            value, depth = stack.pop()
            visited += 1
            if depth > 100 or visited > 100000:
                raise Denied("Model request exceeds its nesting or item limit.")
            if isinstance(value, dict):
                kind = value.get("type")
                if kind == "input_image" and screenshot(value):
                    continue
                if isinstance(kind, str) and kind in {
                    "input_image",
                    "input_file",
                    "image",
                    "document",
                }:
                    return True
                stack.extend((item, depth + 1) for item in value.values())
            elif isinstance(value, list):
                stack.extend((item, depth + 1) for item in value)
        return False

    if remote_content(body):
        raise Denied("Multimedia model inputs are not enabled in this coding beta.")
    if len(body.get("tools", [])) > limits["tools"]:
        raise Denied("This request exceeds your plan’s tool-definition limit.")
    selected = run.get("session_model") or config.models[provider]["id"]
    model = run.get("route") or ai_provider.coding_profiles(config, provider).get(selected)
    if model is None:
        raise Denied("The selected model is unavailable. Start a fresh request and choose a model.")
    searching = False
    if run.get("route"):
        if compact:
            raise Denied("Server compaction is unavailable on stateless OpenRouter runs.")
        key, output_key = config.openrouter_key, "max_output_tokens"
        url, headers = openrouter.URL, openrouter.headers(config)
        effort = openrouter.run_effort(model, run, requested_effort(body))
        body = openrouter.payload(model, body, effort)
    elif provider == "codex":
        key, output_key = ai_provider.key(config), "max_output_tokens"
        url = ai_provider.responses_url(config)
        headers = ai_provider.headers(config)
        if any(
            tool.get("type") not in {"function", "custom", "web_search"}
            for tool in body.get("tools", [])
        ):
            raise Denied("Hosted tools are not included in this beta gateway.")
        searching = any(tool.get("type") == "web_search" for tool in body.get("tools", []))
        if searching:
            # Only provider-hosted search, with a fixed size and call cap set by this service.
            body["tools"] = [
                {"type": "web_search", "search_context_size": "low"}
                if tool.get("type") == "web_search"
                else tool
                for tool in body["tools"]
            ]
            limit = body.get("max_tool_calls")
            body["max_tool_calls"] = min(
                limit if type(limit) is int and limit > 0 else WEB_SEARCH_CALLS, WEB_SEARCH_CALLS
            )
        body["store"] = False
        if body.get("previous_response_id") or body.get("background"):
            raise Denied("Managed builds require inline, stateless requests.")
        body.pop("previous_response_id", None)
        body["background"] = False
        body["service_tier"] = "default"
        efforts = model.get("reasoning_efforts")
        if efforts and not compact:
            body.pop("prompt_cache_retention", None)
            body["prompt_cache_options"] = {"ttl": "30m"}
            reasoning = body.get("reasoning", {})
            if not isinstance(reasoning, dict):
                raise Denied("Invalid Responses reasoning configuration.")
            if set(reasoning) - {"effort", "summary"}:
                raise Denied("This managed workflow supports fixed reasoning effort and summaries.")
            effort = reasoning.get("effort")
            if effort is not None and effort not in efforts:
                raise Denied("The selected model does not support the requested reasoning effort.")
            if run.get("workflow") == "build" or run.get("task_kind") in openrouter.REPLY_EFFORT:
                chosen = openrouter.run_effort(model, {**run, "effort": None}, effort)
                if chosen:
                    reasoning["effort"] = chosen
            if reasoning:
                body["reasoning"] = reasoning
            if body.get("tools"):
                include = body.get("include", [])
                if not isinstance(include, list) or any(
                    not isinstance(item, str) for item in include
                ):
                    raise Denied("Invalid Responses include configuration.")
                body["include"] = list(dict.fromkeys([*include, "reasoning.encrypted_content"]))
        if compact:
            url += "/compact"
            body = {
                key: value
                for key, value in body.items()
                if key in {"input", "instructions", "service_tier"}
            }
    else:
        if (
            body.get("inference_geo", "global") != "global"
            or body.get("speed", "standard") != "standard"
        ):
            raise Denied("Premium inference modes are not enabled for managed builds.")
        key, output_key = config.anthropic_key, "max_tokens"
        url = "https://api.anthropic.com/v1/messages"
        headers = {
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }

        if any(tool.get("type") not in {None, "custom"} for tool in body.get("tools", [])):
            raise Denied("Hosted tools are not included in this beta gateway.")
        beta = request.headers.get("anthropic-beta", "")
        approved_beta = set(model.get("beta_headers", []))
        if beta and not set(beta.split(",")) <= approved_beta:
            raise Denied("This Claude beta capability has not been approved for managed access.")
        if beta:
            headers["anthropic-beta"] = beta
        body["service_tier"] = "standard_only"
        if model.get("claude_effort") and (
            run.get("workflow") == "build" or run.get("task_kind") == "research"
        ):
            output_config = body.get("output_config") or {}
            if not isinstance(output_config, dict):
                raise Denied("Invalid Claude output configuration.")
            body["thinking"] = {"type": "adaptive"}
            body["output_config"] = {**output_config, "effort": model["claude_effort"]}
    if not key:
        raise Denied("This model's commercial billing is not configured yet.")
    try:
        output_limit = min(limits["output_tokens"], model.get("max_output_tokens", 128000))
        default_output = (
            output_limit
            if run.get("workflow") == "build" and model.get("build_reasoning_effort")
            else 4096
        )
        output = min(output_limit, max(1, int(body.get(output_key, default_output))))
    except (ValueError, TypeError) as exc:
        raise Denied("Invalid output limit.") from exc
    if not run.get("route"):
        body["model"] = (
            ai_provider.model(config, model["id"]) if provider == "codex" else model["id"]
        )
    if compact:
        output = 128000
    else:
        body[output_key] = output
    encoded = json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    input_tokens = request_size.estimate(body)
    if not compact and not searching:
        known = await asyncio.to_thread(known_input.tokens, store, run, model["id"], body)
        if known is not None:
            input_tokens = min(input_tokens, known)
    # Hosted search adds page text to the input later, so its hold keeps the larger byte count.
    held_input = len(encoded) + 8192 if searching else input_tokens
    window = model.get("max_input_tokens", 200_000)
    if run.get("route"):
        window -= output
    context_limit = min(window, limits["input_tokens"])
    too_large = input_tokens > context_limit or request_size.ceiling(body) > window
    if run.get("route"):
        model = openrouter.bounded_rates(model, input_tokens)
    elif too_large:
        held_input = await counted_input(body, provider, headers, config)
        too_large = held_input > context_limit
    if too_large:
        raise Denied(
            "This request exceeds the beta model context limit. "
            "Narrow the build or start a fresh run."
        )

    reserve = math.ceil(
        (
            held_input
            * (
                model["input_rate"] * 2
                if provider == "claude_code"
                else model.get("cache_write_rate", model["input_rate"])
            )
            + output * model["output_rate"]
        )
        / 1_000_000
    )
    if searching:
        reserve += WEB_SEARCH_CALLS * WEB_SEARCH_MICROUSD
    effort_used = (
        body.get("reasoning", {}).get("effort") if isinstance(body.get("reasoning"), dict) else None
    )
    fingerprint = (b"compact:" if compact else b"response:") + encoded
    identifier, cached = await asyncio.to_thread(
        store.reserve, run, hashlib.sha256(fingerprint).hexdigest(), reserve, model
    )
    streaming = body.get("stream", False)
    media = "text/event-stream" if streaming else "application/json"
    prepare_ms = round((time.monotonic() - received) * 1000, 2)  # checks before the provider
    if cached is not None:
        return Response(cached, media_type=media)

    def actual_cost(usage, ended, result):
        # Without final usage the provider may have billed the whole reply: many keep writing
        # after a disconnect. The full hold covers that, so it stands.
        amount = None
        if ended == "completed":
            amount = cost(usage, model)
        elif ended == "incomplete":
            amount = unfinished_cost(usage, model)
        if amount is not None and searching:
            amount += searches(result, streaming) * WEB_SEARCH_MICROUSD
        return amount

    async def generate():
        result = bytearray()
        settled = False
        started = time.monotonic()
        first_byte = None
        try:
            async with (
                asyncio.timeout(config.provider_deadline_seconds),
                nullcontext(upstream_client(config))
                if httpx.AsyncClient is _REAL_ASYNC_CLIENT
                else httpx.AsyncClient(
                    timeout=httpx.Timeout(config.provider_deadline_seconds, connect=15),
                    follow_redirects=False,
                    transport=httpx.AsyncHTTPTransport(retries=1),
                ) as client,
            ):
                async with client.stream("POST", url, headers=headers, content=encoded) as upstream:
                    if upstream.status_code != 200:
                        await asyncio.to_thread(store.settle, identifier, 0)
                        settled = True
                        emit(
                            "ai_provider_rejected",
                            provider=provider,
                            model=model["id"],
                            status=upstream.status_code,
                        )
                        if run.get("route"):
                            await asyncio.to_thread(
                                openrouter.unavailable, store, model, upstream.status_code
                            )
                        failure = {
                            "error": {
                                "message": (
                                    f"The provider rejected {model.get('label', model['id'])} "
                                    f"(HTTP {upstream.status_code}). "
                                    "Check model access, configuration, and billing."
                                ),
                                "type": "provider_error",
                            }
                        }
                        if streaming:
                            yield ("event: error\ndata: " + json.dumps(failure) + "\n\n").encode()
                        else:
                            yield json.dumps(failure).encode()
                        return
                    async for chunk in openrouter.checked_chunks(upstream, model, streaming):
                        if first_byte is None:
                            first_byte = round((time.monotonic() - started) * 1000, 2)
                        result.extend(chunk)
                        if len(result) > 16 * 1024 * 1024:
                            raise Denied("Provider response exceeded the 16 MiB limit.")
                        if streaming:
                            yield chunk
                        if await request.is_disconnected():
                            raise Denied("The local agent disconnected.")
            if streaming:
                usage, ended = usage_from_events(bytes(result), provider)
            else:
                response = json.loads(result)
                if not isinstance(response, dict):
                    raise ValueError("Invalid provider response.")
                openrouter.check_identity(response, model)
                usage = response.get("usage", {})
                ended = ""
                if not response.get("error"):
                    if (
                        provider != "codex"
                        or response.get("status") == "completed"
                        or (compact and response.get("object") == "response.compaction")
                    ):
                        ended = "completed"
                    elif response.get("status") == "incomplete":
                        usage, ended = usage or {}, "incomplete"
            await asyncio.to_thread(
                store.settle,
                identifier,
                actual_cost(usage, ended, result),
                bytes(result) if ended == "completed" else None,
                usage,
            )
            settled = True
            emit(
                "ai_settled",
                provider=provider,
                model=model["id"],
                complete=ended == "completed",
                input_tokens=usage.get("input_tokens")
                if type(usage.get("input_tokens")) is int
                else None,
                output_tokens=usage.get("output_tokens")
                if type(usage.get("output_tokens")) is int
                else None,
                duration_ms=round((time.monotonic() - started) * 1000, 2),
                first_byte_ms=first_byte,
                prepare_ms=prepare_ms,
                task_kind=run.get("task_kind"),
                workflow=run.get("workflow"),
                effort=effort_used,
                streaming=bool(streaming),
            )
            if not streaming:
                yield bytes(result)
        except (httpx.HTTPError, ValueError, RecursionError, Denied, TimeoutError, SQLAlchemyError):
            emit("ai_interrupted", provider=provider, model=model["id"])
            if streaming:
                yield (
                    b'event: error\ndata: {"error":{"message":"Managed model '
                    b"connection interrupted. Review partial work before "
                    b'retrying."}}\n\n'
                )
            else:
                yield b'{"error":{"message":"Managed model connection interrupted."}}'
        finally:
            if not settled:
                usage, ended = {}, ""
                if streaming and len(result) <= 16 * 1024 * 1024:
                    try:
                        usage, ended = usage_from_events(bytes(result), provider)
                    except (ValueError, RecursionError):
                        pass
                # Codex can close as soon as it reads the terminal event. If it arrived,
                # settle using the final usage even when the stream generator is cancelled.
                try:
                    await asyncio.shield(
                        asyncio.to_thread(
                            store.settle,
                            identifier,
                            actual_cost(usage, ended, result),
                            bytes(result) if ended == "completed" else None,
                            usage if isinstance(usage, dict) else {},
                        )
                    )
                except SQLAlchemyError:
                    emit("ai_settlement_deferred", provider=provider, model=model["id"])

    return StreamingResponse(
        generate(),
        media_type=media,
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )
