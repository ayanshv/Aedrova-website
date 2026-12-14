import pytest
from test_discovery import public_client  # noqa: F401

from aedrova_site import model_board

MODELS = {
    "acme/fast": {
        "label": "Acme Fast",
        "vendor": "Acme",
        "tier": "Fast",
        "available": True,
        "pricing": {"prompt": "0.0000001", "completion": "0.0000004"},
        "max_input_tokens": 128000,
        "max_output_tokens": 8000,
        "inputs": ["text"],
    },
    "acme/big": {
        "label": "Acme Big",
        "vendor": "Acme",
        "tier": "Flagship",
        "available": True,
        "pricing": {"prompt": "0.000005", "completion": "0.000025"},
        "max_input_tokens": 1000000,
        "max_output_tokens": 128000,
        "inputs": ["text", "image"],
    },
    "other/mid": {
        "label": "Other Mid",
        "vendor": "Other",
        "tier": "Balanced",
        "available": True,
        "pricing": {"prompt": "0.000001", "completion": "0.000004"},
        "max_input_tokens": 200000,
        "max_output_tokens": 32000,
        "inputs": ["text", "file"],
    },
}
DATA = {
    "updated": "2026-12-13",
    "benchmarks": [
        {
            "id": "code",
            "name": "Code Bench",
            "task": "Coding",
            "unit": "%",
            "higher_is_better": True,
            "publisher": "Code Lab",
            "url": "https://example.org/code",
        },
        {
            "id": "think",
            "name": "Think Bench",
            "task": "Reasoning",
            "unit": "%",
            "higher_is_better": True,
            "publisher": "Think Lab",
            "url": "https://example.org/think",
        },
    ],
    "scores": [
        {"model": "acme/big", "benchmark": "code", "value": 80.0, "source_url": "https://a"},
        {"model": "other/mid", "benchmark": "code", "value": 60.5, "source_url": "https://b"},
        {"model": "acme/fast", "benchmark": "code", "value": 40.0, "source_url": "https://c"},
        {"model": "other/mid", "benchmark": "think", "value": 90.0, "source_url": "https://d"},
    ],
    "speed": [
        {"model": "acme/fast", "output_tokens_per_second": 300.0, "source_url": "https://e"},
        {"model": "acme/big", "output_tokens_per_second": 60.0, "source_url": "https://f"},
    ],
    "reports": [
        {"date": "2026-12-13", "title": "December snapshot", "summary": "First release."},
        {"date": "2026-12-20", "title": "Later update", "summary": "Newer."},
    ],
}


OVERALL = {
    **DATA,
    "overall": {"benchmarks": ["code", "think"], "name": "Aedrova overall"},
    "open_weights": [{"model": "other/mid", "source_url": "https://hf.example/other-mid"}],
    "scores": [
        *DATA["scores"],
        {"model": "acme/big", "benchmark": "think", "value": 70.0, "source_url": "https://g"},
    ],
}


def board(**params):
    return model_board.build(DATA, MODELS, params)


def test_blended_price_is_three_parts_input_to_one_part_output_per_million_tokens():
    rows = {row["id"]: row for row in board()["models"]}
    assert rows["acme/fast"]["price"] == pytest.approx((3 * 0.1 + 0.4) / 4)
    assert rows["acme/big"]["input_price"] == pytest.approx(5.0)
    assert rows["acme/big"]["output_price"] == pytest.approx(25.0)


def test_cheapest_and_fastest_lists_are_sorted_and_only_use_real_data():
    result = board()
    assert [r["id"] for r in result["affordable"]] == ["acme/fast", "other/mid", "acme/big"]
    assert [r["id"] for r in result["fastest"]] == ["acme/fast", "acme/big"]


def test_default_benchmark_is_the_one_with_the_most_scores_and_ranks_best_first():
    result = board()
    assert result["benchmark"]["id"] == "code"
    assert [r["id"] for r in result["ranking"]] == ["acme/big", "other/mid", "acme/fast"]
    assert result["ranking"][0]["share"] == pytest.approx(1.0)


def test_unknown_selections_fall_back_instead_of_failing():
    result = board(bench="missing", a="nope", b="acme/big")
    assert result["benchmark"]["id"] == "code"
    assert result["compare"][0]["id"] != result["compare"][1]["id"]
    assert result["compare"][1]["id"] == "acme/big"


def test_best_per_task_names_the_leader_with_its_source():
    best = {row["task"]: row for row in board()["best"]}
    assert best["Coding"]["model"]["id"] == "acme/big"
    assert best["Reasoning"]["model"]["id"] == "other/mid"
    assert best["Reasoning"]["source_url"] == "https://d"


def test_heat_map_leaves_missing_scores_empty_rather_than_zero():
    heat = board()["heat"]
    fast = next(row for row in heat if row["model"]["id"] == "acme/fast")
    assert fast["cells"][1] is None
    assert 0 <= fast["cells"][0]["level"] <= 4


def test_scatter_only_plots_models_with_a_score_and_a_price():
    points = board(bench="think")["scatter"]
    assert [p["id"] for p in points] == ["other/mid"]
    assert all(0 <= p["x"] <= 1 and 0 <= p["y"] <= 1 for p in points)


def test_scatter_labels_never_overlap():
    crowded = {f"v/m{i}": {**MODELS["acme/big"], "label": f"Model number {i}"} for i in range(6)}
    data = {
        **DATA,
        "scores": [
            {"model": f"v/m{i}", "benchmark": "code", "value": 50 + i * 0.1, "source_url": "s"}
            for i in range(6)
        ],
    }
    boxes = [
        p["label_box"] for p in model_board.build(data, crowded, {})["scatter"] if p["label_box"]
    ]
    assert boxes
    for i, a in enumerate(boxes):
        for b in boxes[i + 1 :]:
            assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1]


def test_overall_averages_required_benchmarks_and_skips_incomplete_models():
    rows = model_board.build(OVERALL, MODELS, {})["overall"]
    assert [r["id"] for r in rows] == ["other/mid", "acme/big"]
    assert rows[0]["overall"] == pytest.approx((60.5 + 90.0) / 2)
    assert rows[1]["overall"] == pytest.approx(75.0)
    assert all(0 < r["height"] <= 1 for r in rows)


def test_overall_filter_splits_open_weights_from_proprietary():
    open_rows = model_board.build(OVERALL, MODELS, {"weights": "open"})["overall"]
    closed = model_board.build(OVERALL, MODELS, {"weights": "proprietary"})["overall"]
    assert [r["id"] for r in open_rows] == ["other/mid"]
    assert [r["id"] for r in closed] == ["acme/big"]
    unknown = model_board.build(OVERALL, MODELS, {"weights": "nonsense"})
    assert unknown["weights"] == "all" and len(unknown["overall"]) == 2


def test_vendor_colour_follows_the_lab_not_the_rank():
    models = {**MODELS, "openai/x": {**MODELS["acme/big"], "vendor": "OpenAI"}}
    data = {
        **OVERALL,
        "scores": [
            *OVERALL["scores"],
            {"model": "openai/x", "benchmark": "code", "value": 1, "source_url": "s"},
            {"model": "openai/x", "benchmark": "think", "value": 1, "source_url": "s"},
        ],
    }
    tone = {r["id"]: r["tone"] for r in model_board.build(data, models, {})["overall"]}
    assert tone["openai/x"] == "openai"
    assert tone["acme/big"] == "other"


def test_reports_are_newest_first():
    assert [r["title"] for r in board()["reports"]] == ["Later update", "December snapshot"]


def test_scores_without_a_source_or_for_unlisted_models_are_ignored():
    data = {
        **DATA,
        "scores": [
            *DATA["scores"],
            {"model": "acme/fast", "benchmark": "think", "value": 99.0},
            {"model": "ghost/model", "benchmark": "code", "value": 99.0, "source_url": "x"},
        ],
    }
    result = model_board.build(data, MODELS, {})
    assert all(r["id"] != "ghost/model" for r in result["ranking"])
    assert result["best"][1]["model"]["id"] == "other/mid"


def test_shipped_benchmark_file_is_sourced_and_matches_the_catalog():
    data = model_board.load()
    ids = {b["id"] for b in data["benchmarks"]}
    for score in data["scores"]:
        assert score["model"] in model_board.MODELS
        assert score["benchmark"] in ids
        assert score["source_url"].startswith("https://")
        assert "llmleaderboard.com" not in score["source_url"]
    for row in data["speed"] + data["open_weights"]:
        assert row["source_url"].startswith("https://")
    assert set(data["overall"]["benchmarks"]) <= ids


def test_models_page_is_public_listed_and_works_without_scripts(public_client):  # noqa: F811
    response = public_client.get("/models?bench=nope&a=x&b=y")
    assert response.status_code == 200
    text = response.text
    assert text.index("Best overall") < text.index("Cost and capability")
    for heading in (
        "Best overall",
        "Cost and capability",
        "Score heat map",
        "Ranking",
        "Best model for each task",
        "Most affordable",
        "Fastest",
        "Compare two models",
        "Latest reports",
    ):
        assert heading in text
    assert "<svg" in text and "style=" not in text
    assert "index, follow" in text
    assert "<loc>https://aedrova.com/models</loc>" in public_client.get("/sitemap.xml").text
    assert "/models" in public_client.get("/llms.txt").text
    assert 'href="/models"' in public_client.get("/").text


def test_models_page_is_described_for_search_engines(public_client):  # noqa: F811
    import json
    import re

    text = public_client.get("/models?bench=livebench-2-agentic&a=x").text
    assert '<link rel="canonical" href="https://aedrova.com/models">' in text
    blocks = re.findall(r'<script type="application/ld\+json">(.*?)</script>', text, re.S)
    graph = [json.loads(b) for b in blocks]
    dataset = next(g for g in graph if g.get("@type") == "Dataset")
    assert dataset["url"] == "https://aedrova.com/models"
    assert dataset["dateModified"] == model_board.load()["updated"]
    assert dataset["isAccessibleForFree"] is True
    assert "Claude" in " ".join(dataset["keywords"])


def test_models_page_invites_readers_to_try_the_models(public_client):  # noqa: F811
    text = public_client.get("/models").text
    assert 'class="models-cta"' in text
    assert 'href="/waitlist"' in text[text.index('class="models-cta"') :]


def test_overall_bars_carry_their_lab_logo():
    models = {**MODELS, "openai/x": {**MODELS["acme/big"], "vendor": "OpenAI"}}
    data = {
        **OVERALL,
        "scores": [
            *OVERALL["scores"],
            {"model": "openai/x", "benchmark": "code", "value": 1, "source_url": "s"},
            {"model": "openai/x", "benchmark": "think", "value": 1, "source_url": "s"},
        ],
    }
    logos = {r["id"]: r["logo"] for r in model_board.build(data, models, {})["overall"]}
    assert logos["openai/x"] == "/static/tools/openai.svg"
    assert logos["acme/big"] is None


def test_every_catalog_lab_has_a_shipped_logo():
    from pathlib import Path

    static = Path(model_board.__file__).with_name("static")
    for row in model_board.MODELS.values():
        path = model_board.LOGOS[row["vendor"]]
        assert (static / path.removeprefix("/static/")).is_file()


def test_overall_chart_draws_logos(public_client):  # noqa: F811
    text = public_client.get("/models").text
    chart = text[
        text.index('class="overall-chart"') : text.index(
            "</svg>", text.index('class="overall-chart"')
        )
    ]
    assert 'href="/static/tools/anthropic.svg"' in chart
