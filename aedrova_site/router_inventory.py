"""Read public metadata only. Never grant new inference permissions."""

import threading
import time
from decimal import Decimal, DecimalException
from threading import Lock

import httpx

from aedrova_site.observability import emit

_lock = Lock()
_due = time.monotonic() + 3600


def sync(rows, data):
    remote = {r["id"]: r for r in data}
    if not remote or not rows.keys() & remote.keys():
        raise ValueError("Empty or invalid catalog")
    for key, row in rows.items():
        item = remote.get(key)
        row["available"] = bool(item)
        if not item:
            continue
        pricing = item["pricing"]
        rates = [pricing, *pricing.get("overrides", [])]

        def rate(name, rates=rates):
            return max(int(Decimal(p.get(name) or "0") * 10**12) for p in rates)

        context = item["context_length"]
        output = item["top_provider"]["max_completion_tokens"] or context
        if min(rate("prompt"), rate("completion"), context, output) <= 0:
            raise ValueError("Incomplete model pricing or limits")
        row.update(
            pricing=pricing,
            input_rate=rate("prompt"),
            output_rate=rate("completion"),
            cache_write_rate=max(
                rate("prompt"), rate("input_cache_write"), rate("input_cache_write_1h")
            ),
            max_input_tokens=context,
            max_output_tokens=output,
            inputs=item["architecture"]["input_modalities"],
            parameters=item["supported_parameters"],
            high_usage="astra" in key
            or "fable" in key
            or Decimal(pricing["completion"]) >= Decimal("0.00004"),
        )
    return rows


def refresh(rows):
    """Refresh on the first catalog check after one hour, once per worker.

    The fetch runs on its own thread: the request that notices the catalog is due goes on
    with the current one instead of waiting up to four seconds for openrouter.ai.
    """
    if time.monotonic() < _due or not _lock.acquire(blocking=False):
        return
    thread = threading.Thread(target=_refresh, args=(rows,), name="router-catalog", daemon=True)
    thread.start()
    return thread


def _refresh(rows):
    """Called with _lock held; releases it."""
    global _due
    try:
        if time.monotonic() < _due:
            return
        _due = time.monotonic() + 300
        data = (
            httpx.get("https://openrouter.ai/api/v1/models", timeout=4, follow_redirects=False)
            .raise_for_status()
            .json()["data"]
        )
        updated = sync({k: dict(v) for k, v in rows.items()}, data)
        for k, row in updated.items():
            params = set(row["parameters"])
            if (
                not {"tools", "structured_outputs"} <= params
                or not set(rows[k]["parameters"]) <= params
            ):
                row["available"] = False
                emit("router_review_required", model=k)
        vendors = {key.split("/")[0] for key in rows}
        candidates = [
            r["id"]
            for r in data
            if r["id"].split("/")[0] in vendors
            and r["id"] not in rows
            and ":" not in r["id"]
            and "tools" in r["supported_parameters"]
        ]
        rows.update(updated)
        emit(
            "router_catalog_updated",
            available=sum(m["available"] for m in rows.values()),
            unreviewed=len(candidates),
        )
        _due = time.monotonic() + 3600
    except (httpx.HTTPError, KeyError, ValueError, TypeError, DecimalException, OverflowError):
        emit("router_catalog_refresh_failed")
    finally:
        _lock.release()
