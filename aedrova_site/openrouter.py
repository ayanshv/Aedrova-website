"""Reviewed model inventory, workspace policy and stateless Responses transport."""

import hashlib
import json
import re
import time
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from uuid import UUID

from sqlalchemy import text

from aedrova_site import router_inventory
from aedrova_site.store_errors import Denied

URL = "https://openrouter.ai/api/v1/responses"
INVENTORY = Path(__file__).with_name("router_models.json")
HAIKU = "anthropic/claude-haiku-5.5"
EFFORTS = ("low", "medium", "high", "xhigh")
AUTO_BUILD_CEILING = "high"
MODELS = json.loads(INVENTORY.read_text()) if INVENTORY.exists() else {}


def validate(config):
    if not config.openrouter_enabled:
        return
    if not config.openrouter_key.strip() or not config.openrouter_approved:
        raise ValueError("OpenRouter requires a server key and an approved catalog.")
    if not isinstance(config.openrouter_approved, dict):
        raise ValueError("Expected an OpenRouter model-to-efforts map.")
    if not isinstance(config.openrouter_extensions, dict):
        raise ValueError("Invalid route extensions")
    for key, features in config.openrouter_extensions.items():
        if (
            key not in config.openrouter_approved
            or not isinstance(features, list)
            or any(f not in ("screenshots", "encrypted_reasoning") for f in features)
            or ("screenshots" in features and "image" not in MODELS.get(key, {}).get("inputs", []))
            or ("encrypted_reasoning" in features and not config.openrouter_approved[key])
        ):
            raise ValueError("Unqualified route extension")
    for key, efforts in config.openrouter_approved.items():
        row = MODELS.get(key)
        if (
            not row
            or not row["available"]
            or not {"tools", "structured_outputs"} <= set(row["parameters"])
            or not isinstance(efforts, list)
            or any(e not in EFFORTS for e in efforts)
            or (efforts and "reasoning" not in row["parameters"])
        ):
            raise ValueError(f"Invalid OpenRouter approval for {key}")
    if config.free_enabled and HAIKU not in config.openrouter_approved:
        raise ValueError("Free access requires approved Haiku 5.5.")


def canonical(workspace):
    try:
        return str(UUID(str(workspace)))
    except ValueError:
        return workspace


def revision(config, store, workspace):
    router_inventory.refresh(MODELS)
    values = [
        config.openrouter_extensions,
        config.openrouter_approved,
        restrictions(store, workspace),
        MODELS,
    ]
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:16]


def restrictions(store, workspace):
    workspace = canonical(workspace)
    with store.single() as db:
        value = db.scalar(
            text("SELECT policy FROM model_policy WHERE workspace=:w"), {"w": workspace}
        )
    return json.loads(value) if value else {"providers": [], "models": []}


def restrict(store, workspace, policy):
    workspace = canonical(workspace)
    if (
        not set(policy["providers"]) <= {m["vendor"] for m in MODELS.values()}
        or not set(policy["models"]) <= MODELS.keys()
    ):
        raise Denied("Unknown provider or model.")
    with store.tx() as db:
        db.execute(
            text(
                "INSERT INTO model_policy(workspace,policy) VALUES(:w,:p) "
                "ON CONFLICT(workspace) DO UPDATE SET policy=excluded.policy"
            ),
            {"w": workspace, "p": json.dumps(policy)},
        )


def profiles(config, store, workspace):
    router_inventory.refresh(MODELS)
    policy = restrictions(store, workspace)
    result = {}
    for key, row in MODELS.items():
        if (
            key not in config.openrouter_approved
            or not row["available"]
            or key in policy["models"]
            or row["vendor"] in policy["providers"]
        ):
            continue
        efforts = [e for e in EFFORTS if e in config.openrouter_approved[key]]
        short = "or-" + key.replace("/", ".")
        result[short] = {
            **row,
            "id": short,
            "router_id": key,
            "screenshots": "screenshots" in config.openrouter_extensions.get(key, [])
            and "image" in row["inputs"],
            "encrypted_reasoning": "encrypted_reasoning"
            in config.openrouter_extensions.get(key, []),
            "provider": "codex",
            "reasoning_efforts": efforts,
            **({"build_reasoning_effort": build_effort(efforts)} if efforts else {}),
        }
    return result


# Auto's effort for a reply, by what the desktop says the reply needs. Reasoning comes before
# the first visible word, so a greeting or a quick explanation answered at High effort makes
# the person wait for thinking the answer never needed. Builds keep build_effort below.
REPLY_EFFORT = {"general": "low", "context": "medium", "research": "medium"}


def nearest_effort(efforts, target):
    """The strongest approved effort at or below `target`, else the lightest approved one."""
    allowed = [e for e in EFFORTS if e in efforts]
    if not allowed:
        return None
    below = [e for e in allowed if EFFORTS.index(e) <= EFFORTS.index(target)]
    return below[-1] if below else allowed[0]


def run_effort(model, run, requested=None):
    """The reasoning effort for one model request on a run.

    A person's own pick for the run always applies. Otherwise builds use the model's build
    effort and replies use REPLY_EFFORT for their kind. A request may ask for less than that
    (the desktop's step checklist and Bud tool choice do), never for more: lowering effort
    only lowers cost, so it needs no new approval.
    """
    efforts = list(model.get("reasoning_efforts") or ())
    if not efforts:
        return None
    chosen = run.get("effort")
    if not chosen:
        kind = run.get("task_kind") or "general"
        if run.get("workflow") == "build" or kind not in REPLY_EFFORT:
            chosen = model.get("build_reasoning_effort") or build_effort(efforts)
        else:
            chosen = nearest_effort(efforts, REPLY_EFFORT[kind])
    if (
        isinstance(requested, str)
        and requested in efforts
        and chosen in EFFORTS
        and EFFORTS.index(requested) < EFFORTS.index(chosen)
    ):
        return requested
    return chosen


def build_effort(efforts):
    """Auto builds use the strongest approved effort up to High; Extra high stays manual."""
    ceiling = EFFORTS.index(AUTO_BUILD_CEILING)
    capped = [e for e in efforts if EFFORTS.index(e) <= ceiling]
    return capped[-1] if capped else efforts[0]


def unavailable(store, model, status):
    """Only upstream availability errors affect subsequent Auto selections."""
    if status not in (429, 502, 503, 504):
        return
    with store.tx() as db:
        db.execute(
            text(
                "INSERT INTO model_outage(model,until_time) VALUES(:m,:t) "
                "ON CONFLICT(model) DO UPDATE SET until_time=excluded.until_time"
            ),
            {"m": model["router_id"], "t": int(time.time()) + 60},
        )


def select(config, store, workspace, plan, choice=None, tier="Balanced", *, task_kind="general"):
    rows = profiles(config, store, workspace)
    if plan not in ("monthly", "annual"):
        if plan != "free" or choice not in (None, "auto"):
            raise Denied("Manual model selection requires a paid seat.")
        rows = {k: v for k, v in rows.items() if v["router_id"] == HAIKU}
    if choice not in (None, "auto"):
        if choice in rows:
            return rows[choice]
        raise Denied("Selected model unavailable. Choose another model or Aedrova Auto.")
    with store.single() as db:
        blocked = set(
            db.scalars(
                text("SELECT model FROM model_outage WHERE until_time>:now"),
                {"now": int(time.time())},
            )
        )

    def rank(row):
        # Compare qualified features within a quality tier. Preserve catalog order on ties.
        if task_kind == "visual":
            return (row["screenshots"],)
        if task_kind in {"research", "repository"}:
            return (row["max_input_tokens"], row["max_output_tokens"])
        if task_kind in {"debug", "engineering"}:
            return (
                bool(row["reasoning_efforts"]),
                row["encrypted_reasoning"],
                row["max_output_tokens"],
            )
        return ()

    ordered = sorted(rows.values(), key=rank, reverse=True)
    if task_kind == "visual" and any(
        row["screenshots"] and row["router_id"] not in blocked for row in ordered
    ):
        ordered = [row for row in ordered if row["screenshots"]]
    skipped = []
    for group in dict.fromkeys([tier, "Flagship", "Balanced", "Fast"]):
        for row in ordered:
            if row["tier"] != group:
                continue
            if row["router_id"] in blocked:
                skipped.append(row["label"])
                continue
            if skipped:
                return {**row, "fallback_from": skipped[0]}
            if plan != "free" and group != tier:
                return {**row, "fallback_from": tier + " tier"}
            return row
    raise Denied("No approved model available for this workspace and plan.")


def headers(config):
    return {"Authorization": "Bearer " + config.openrouter_key, "Content-Type": "application/json"}


def payload(model, body, effort=None):
    # Construct the wire envelope from scratch. Never forward client routing, plugins or keys.
    if body.get("previous_response_id") or body.get("background"):
        raise Denied("OpenRouter requires inline stateless requests.")
    if any(
        tool.get("type") != "function"
        or not isinstance(tool.get("name"), str)
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", tool["name"])
        for tool in body.get("tools", [])
    ):
        raise Denied("Only local function tools are qualified on this route.")
    if not isinstance(body.get("input"), (list, str)):
        raise Denied("Expected inline Responses input.")
    out = {
        k: body[k]
        for k in (
            "input",
            "instructions",
            "tools",
            "tool_choice",
            "stream",
            "text",
            "max_output_tokens",
        )
        if k in body
    }
    if body.get("parallel_tool_calls") and "parallel_tool_calls" in model["parameters"]:
        out["parallel_tool_calls"] = True
    if model.get("encrypted_reasoning") and effort:
        out["include"] = ["reasoning.encrypted_content"]
    if effort:
        if effort not in model["reasoning_efforts"]:
            raise Denied("Unsupported reasoning effort.")
        out["reasoning"] = {"effort": effort}
    out.update(
        model=model["router_id"],
        store=False,
        provider={"require_parameters": True, "zdr": True, "data_collection": "deny"},
    )
    return out


def charge(usage):
    """Convert the provider's total USD into ledger microdollars, rounding up once."""
    try:
        amount = Decimal(str(usage.get("cost")))
        if amount.is_finite() and 0 <= amount <= 1000:
            return int((amount * 1_000_000).to_integral_value(rounding=ROUND_CEILING))
    except (InvalidOperation, AttributeError):
        pass
    return None


def bounded_rates(model, bound):
    """Use only pricing tiers reachable within this request's conservative input bound."""

    pricing = model["pricing"]
    tiers = [
        pricing,
        *[t for t in pricing.get("overrides", []) if t.get("min_prompt_tokens", 0) <= bound],
    ]

    def maximum(*names):
        return max(
            int((Decimal(t.get(name) or "0") * 10**12).to_integral_value(rounding=ROUND_CEILING))
            for name in names
            for t in tiers
        )

    return {
        **model,
        "input_rate": maximum("prompt"),
        "output_rate": maximum("completion"),
        "cache_write_rate": maximum("prompt", "input_cache_write", "input_cache_write_1h"),
    }


def check_identity(result, model):
    """Some events omit the model. Never accept a reported change of route."""
    if model.get("router_id") and "model" in result and result["model"] != model["router_id"]:
        raise Denied("Upstream model identity changed. Start a fresh request.")


async def checked_chunks(upstream, model, streaming):
    """Check identity before forwarding an SSE event, including across HTTP chunks."""
    if not streaming or not model.get("router_id"):
        async for chunk in upstream.aiter_bytes():
            yield chunk
        return
    pending = bytearray()
    seen = 0
    async for chunk in upstream.aiter_bytes():
        seen += len(chunk)
        if seen > 16 * 1024 * 1024:
            raise Denied("Provider response exceeded the 16 MiB limit.")
        pending.extend(chunk)
        if b"\n" not in chunk:
            continue
        lines = pending.split(b"\n")
        pending = lines.pop()
        for line in lines:
            if line.startswith(b"data:") and line[5:].strip() not in (b"", b"[DONE]"):
                event = json.loads(line[5:])
                if not isinstance(event, dict):
                    raise Denied("Invalid upstream event.")
                check_identity(event, model)
                if isinstance(event.get("response"), dict):
                    check_identity(event["response"], model)
            yield bytes(line) + b"\n"
    if pending.strip() and pending.strip() != b"data: [DONE]":
        raise Denied("Incomplete provider event.")
