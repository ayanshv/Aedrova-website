"""Public model leaderboard: catalog prices plus benchmark scores from their publishers.

Every score and speed figure carries the URL it came from. A value without a source,
or for a model outside the reviewed catalog, is ignored rather than guessed.
"""

import json
import math
from pathlib import Path

from aedrova_site.openrouter import MODELS

DATA = Path(__file__).with_name("model_benchmarks.json")
EMPTY = {
    "updated": "",
    "benchmarks": [],
    "scores": [],
    "speed": [],
    "reports": [],
    "overall": {"benchmarks": [], "name": ""},
    "open_weights": [],
}
# Three labs get their own validated hue; every other lab shares a neutral so no two
# similar colours ever sit side by side. Names are always printed under the bars.
TONES = {"OpenAI": "openai", "Anthropic": "anthropic", "Google": "google"}
WEIGHTS = ("all", "open", "proprietary")
# Provider marks already shipped for the homepage (see static/tools/LICENSE.md).
LOGOS = {
    vendor: f"/static/tools/{name}.svg"
    for vendor, name in {
        "OpenAI": "openai",
        "Anthropic": "anthropic",
        "Google": "gemini",
        "xAI": "grok",
        "DeepSeek": "deepseek",
        "Qwen": "qwen",
        "Z.ai": "zai",
        "Moonshot AI": "moonshot",
        "Mistral": "mistral",
        "MiniMax": "minimax",
    }.items()
}
# Scatter geometry, in the SVG's own units (viewBox 640 x 380).
PLOT_LEFT, PLOT_WIDTH, PLOT_BOTTOM, PLOT_HEIGHT = 56, 564, 330, 300
CHAR_WIDTH, LABEL_HEIGHT = 6.2, 13
TASK_ORDER = ("Coding", "Agents", "Reasoning", "Browsing", "Computer use", "Knowledge")


def load():
    if not DATA.exists():
        return dict(EMPTY)
    return {**EMPTY, **json.loads(DATA.read_text())}


def _per_million(value):
    try:
        return float(value) * 1_000_000
    except (TypeError, ValueError):
        return None


def _catalog(models):
    rows = []
    for key, row in models.items():
        if not row.get("available"):
            continue
        pricing = row.get("pricing", {})
        inp, out = _per_million(pricing.get("prompt")), _per_million(pricing.get("completion"))
        rows.append(
            {
                "id": key,
                "label": row.get("label", key),
                "vendor": row.get("vendor", ""),
                "tier": row.get("tier", ""),
                "context": row.get("max_input_tokens"),
                "max_output": row.get("max_output_tokens"),
                "inputs": row.get("inputs", []),
                "input_price": inp,
                "output_price": out,
                # Typical agent work reads far more than it writes: three parts input to one output.
                "price": (3 * inp + out) / 4 if inp is not None and out is not None else None,
            }
        )
    return rows


def _sourced(items, known):
    return [
        item
        for item in items
        if item.get("model") in known
        and isinstance(item.get("source_url"), str)
        and item["source_url"]
    ]


def _level(value, low, high, higher_is_better):
    if high == low:
        return 4
    share = (value - low) / (high - low)
    return round(4 * (share if higher_is_better else 1 - share))


def build(data, models, params):
    catalog = _catalog(models)
    by_id = {row["id"]: row for row in catalog}
    benchmarks = list(data.get("benchmarks", []))
    bench_ids = {b["id"] for b in benchmarks}
    scores = [s for s in _sourced(data.get("scores", []), by_id) if s.get("benchmark") in bench_ids]
    table = {(s["model"], s["benchmark"]): s for s in scores}
    for row in catalog:
        row["scores"] = {b["id"]: table.get((row["id"], b["id"])) for b in benchmarks}

    counts = {b["id"]: sum(1 for s in scores if s["benchmark"] == b["id"]) for b in benchmarks}
    default = max(benchmarks, key=lambda b: counts[b["id"]], default=None)
    chosen = next((b for b in benchmarks if b["id"] == params.get("bench")), default)

    ranking, scatter = [], []
    if chosen:
        better = chosen.get("higher_is_better", True)
        scored = [r for r in catalog if r["scores"][chosen["id"]]]
        scored.sort(key=lambda r: r["scores"][chosen["id"]]["value"], reverse=better)
        values = [r["scores"][chosen["id"]]["value"] for r in scored]
        top = max(values, default=0) or 1
        ranking = [
            {
                **r,
                "value": r["scores"][chosen["id"]]["value"],
                "share": r["scores"][chosen["id"]]["value"] / top,
            }
            for r in scored
        ]
        priced = [r for r in ranking if r["price"]]
        if priced:
            # Prices span two orders of magnitude, so the cost axis is logarithmic.
            prices = [math.log10(r["price"]) for r in priced]
            lo_p, hi_p = min(prices), max(prices)
            lo_v, hi_v = min(values), max(values)
            for r in priced:
                scatter.append(
                    {
                        **r,
                        "x": (math.log10(r["price"]) - lo_p) / (hi_p - lo_p)
                        if hi_p > lo_p
                        else 0.5,
                        "y": (r["value"] - lo_v) / (hi_v - lo_v) if hi_v > lo_v else 0.5,
                    }
                )
            _place_labels(scatter)

    heat = []
    ranges = {}
    for b in benchmarks:
        vals = [s["value"] for s in scores if s["benchmark"] == b["id"]]
        if vals:
            ranges[b["id"]] = (min(vals), max(vals))
    for row in catalog:
        cells = []
        for b in benchmarks:
            score = row["scores"][b["id"]]
            if score is None:
                cells.append(None)
                continue
            low, high = ranges[b["id"]]
            level = _level(score["value"], low, high, b.get("higher_is_better", True))
            cells.append({**score, "level": level})
        if any(cells):
            heat.append({"model": row, "cells": cells})

    best = []
    for task in TASK_ORDER:
        # Each task is judged on its best-covered benchmark, so leaders are comparable.
        options = [b for b in benchmarks if b.get("task") == task and counts[b["id"]]]
        if not options:
            continue
        bench = max(options, key=lambda b: counts[b["id"]])
        entries = [s for s in scores if s["benchmark"] == bench["id"]]
        pick = max if bench.get("higher_is_better", True) else min
        top = pick(entries, key=lambda s: s["value"])
        best.append(
            {
                "task": task,
                "benchmark": bench,
                "model": by_id[top["model"]],
                "value": top["value"],
                "source_url": top["source_url"],
            }
        )

    open_ids = {row["model"] for row in _sourced(data.get("open_weights", []), by_id)}
    weights = params.get("weights") if params.get("weights") in WEIGHTS else "all"
    required = [b for b in data.get("overall", {}).get("benchmarks", []) if b in bench_ids]
    overall = []
    for row in catalog:
        row["open_weights"] = row["id"] in open_ids
        row["tone"] = TONES.get(row["vendor"], "other")
        row["logo"] = LOGOS.get(row["vendor"])
        found = [row["scores"][b] for b in required]
        if not required or not all(found):
            continue
        if weights == "open" and not row["open_weights"]:
            continue
        if weights == "proprietary" and row["open_weights"]:
            continue
        overall.append({**row, "overall": sum(s["value"] for s in found) / len(found)})
    overall.sort(key=lambda r: r["overall"], reverse=True)
    for row in overall:
        row["height"] = max(row["overall"], 1) / 100

    affordable = sorted((r for r in catalog if r["price"] is not None), key=lambda r: r["price"])
    speeds = {s["model"]: s for s in _sourced(data.get("speed", []), by_id)}
    fastest = sorted(
        (
            {**by_id[key], "speed": row}
            for key, row in speeds.items()
            if isinstance(row.get("output_tokens_per_second"), (int, float))
        ),
        key=lambda r: r["speed"]["output_tokens_per_second"],
        reverse=True,
    )

    ordered = sorted(catalog, key=lambda r: (r["vendor"], r["label"]))
    first, second = by_id.get(params.get("a")), by_id.get(params.get("b"))

    def other(than):
        return next((r for r in ordered if than is None or r["id"] != than["id"]), None)

    if first is None:
        first = other(second)
    if second is None or second["id"] == first["id"]:
        second = other(first)

    return {
        "updated": data.get("updated", ""),
        "benchmarks": benchmarks,
        "benchmark": chosen,
        "models": catalog,
        "ordered": ordered,
        "ranking": ranking,
        "scatter": scatter,
        "heat": heat,
        "best": best,
        "affordable": affordable,
        "fastest": fastest,
        "compare": [first, second],
        "reports": sorted(data.get("reports", []), key=lambda r: r.get("date", ""), reverse=True),
        "vendors": sorted({r["vendor"] for r in catalog}),
        "price_ticks": _ticks(scatter),
        "overall": overall,
        "overall_info": {
            **data.get("overall", {}),
            "parts": [b for b in benchmarks if b["id"] in required],
        },
        "weights": weights,
    }


def _overlaps(a, b):
    return not (a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1])


def _place_labels(points):
    """Label the strongest models first; a label that would collide is left to the hover title."""
    placed = []
    for p in points:
        p["cx"] = PLOT_LEFT + p["x"] * PLOT_WIDTH
        p["cy"] = PLOT_BOTTOM - p["y"] * PLOT_HEIGHT
        p["label_box"] = None
    dots = [(p["cx"] - 6, p["cy"] - 6, p["cx"] + 6, p["cy"] + 6) for p in points]
    for p in sorted(points, key=lambda q: q["value"], reverse=True):
        width = len(p["label"]) * CHAR_WIDTH
        top, bottom = p["cy"] - LABEL_HEIGHT / 2, p["cy"] + LABEL_HEIGHT / 2
        right = (p["cx"] + 9, top, p["cx"] + 9 + width, bottom)
        left = (p["cx"] - 9 - width, top, p["cx"] - 9, bottom)
        above = (p["cx"] - width / 2, top - 11, p["cx"] + width / 2, bottom - 11)
        below = (p["cx"] - width / 2, top + 11, p["cx"] + width / 2, bottom + 11)
        options = (("start", right), ("end", left), ("middle", above), ("middle", below))
        for side, box in options:
            inside = box[0] >= PLOT_LEFT - 50 and box[2] <= PLOT_LEFT + PLOT_WIDTH + 14
            clear = not any(_overlaps(box, other) for other in placed)
            clear = clear and not any(
                _overlaps(box, dot) for dot, q in zip(dots, points, strict=True) if q is not p
            )
            if inside and clear:
                placed.append(box)
                p["label_box"] = box
                p["anchor"] = side
                p["label_x"] = {"start": box[0], "end": box[2]}.get(side, p["cx"])
                p["label_y"] = box[3] - 3
                break


def _ticks(points):
    """Decade ticks ($0.10, $1, $10) placed on the scatter's logarithmic cost axis."""
    if len(points) < 2:
        return []
    logs = [math.log10(p["price"]) for p in points]
    lo, hi = min(logs), max(logs)
    if hi <= lo:
        return []
    return [
        {"label": f"${10**d:g}", "x": (d - lo) / (hi - lo)}
        for d in range(math.ceil(lo), math.floor(hi) + 1)
    ]


def page_context(params):
    return build(load(), MODELS, params)
