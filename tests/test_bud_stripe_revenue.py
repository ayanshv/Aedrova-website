"""Stripe revenue read: two equal windows of balance transactions, paged, totalled per currency."""

import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from test_bud_write_tools import FakeConnections, tool

from aedrova_site.bud_tools import stripe as stripe_tools
from aedrova_site.bud_tools import validate
from aedrova_site.bud_tools.registry import toolset
from aedrova_site.config import Config
from aedrova_site.store import Denied

ACCOUNT = "acct_Aedrova123"
NOW = 1_800_000_000
DAY = 86400


def txn(tid, kind, amount, fee, created, currency="usd"):
    return {
        "id": tid,
        "object": "balance_transaction",
        "type": kind,
        "amount": amount,
        "fee": fee,
        "net": amount - fee,
        "currency": currency,
        "created": created,
        "status": "available",
    }


class Ledger:
    """A fake /v1/balance_transactions that filters by created and pages by starting_after."""

    def __init__(self, rows, *, always_more=False):
        self.rows = sorted(rows, key=lambda r: r["created"], reverse=True)
        self.queries, self.headers = [], []
        self.always_more = always_more

    def __call__(self, request):
        url = urlsplit(str(request.url))
        assert request.method == "GET"
        assert (url.scheme, url.netloc, url.path) == (
            "https",
            "api.stripe.com",
            "/v1/balance_transactions",
        )
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        self.queries.append(query)
        self.headers.append(request.headers)
        rows = [
            r
            for r in self.rows
            if int(query["created[gte]"]) <= r["created"] < int(query["created[lt]"])
        ]
        if self.always_more:
            page = [txn(f"txn_{len(self.queries)}", "charge", 100, 3, NOW - 10)]
            return httpx.Response(200, json={"object": "list", "data": page, "has_more": True})
        if "starting_after" in query:
            ids = [r["id"] for r in rows]
            rows = rows[ids.index(query["starting_after"]) + 1 :]
        limit = int(query["limit"])
        return httpx.Response(
            200,
            json={"object": "list", "data": rows[:limit], "has_more": len(rows) > limit},
        )

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))


@pytest.fixture(autouse=True)
def frozen(monkeypatch):
    monkeypatch.setattr(stripe_tools, "_now", lambda: NOW)


def run(ledger, input=None):
    revenue = tool("stripe.revenue")
    clean = validate(revenue, input or {})
    with ledger.client() as client:
        return revenue.run(client, "stripe-token", ACCOUNT, clean, "task-1:1")


def test_revenue_is_a_plain_read_offered_without_the_write_flag():
    revenue = tool("stripe.revenue")
    assert revenue.effect == "read" and revenue.risk == "low"
    assert revenue.scopes == frozenset()
    assert revenue.verify is None and revenue.find is None
    connections = FakeConnections("stripe", ACCOUNT, "", Config())  # writes off, no scopes
    available = {
        t.name for t, _ in toolset(connections, {"version": 1, "role": "Finance"}, "u").available
    }
    assert "stripe.revenue" in available
    assert "stripe.read_balance" in available


def test_days_are_bounded_and_default_to_30():
    revenue = tool("stripe.revenue")
    assert revenue.schema["properties"]["days"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 90,
        "description": "Length of the window in days, ending now (default 30)",
    }
    for bad in (0, 91, "30"):
        with pytest.raises(Denied):
            validate(revenue, {"days": bad})
    ledger = Ledger([])
    result = run(ledger)
    assert result["days"] == 30
    assert result["window"] == {"start": NOW - 30 * DAY, "end": NOW}


def test_exact_queries_for_both_windows_and_paging():
    start, middle = NOW - 7 * DAY, NOW - 14 * DAY
    current = [txn(f"txn_c{i}", "charge", 1000, 59, NOW - 100 - i) for i in range(150)]
    previous = [txn("txn_p1", "charge", 5000, 175, start - 50)]
    ledger = Ledger(current + previous)

    result = run(ledger, {"days": 7})

    assert ledger.queries == [
        {"created[gte]": str(start), "created[lt]": str(NOW), "limit": "100"},
        {
            "created[gte]": str(start),
            "created[lt]": str(NOW),
            "limit": "100",
            "starting_after": "txn_c99",
        },
        {"created[gte]": str(middle), "created[lt]": str(start), "limit": "100"},
    ]
    # A read: authenticated, never an idempotency key.
    assert all(h["Authorization"] == "Bearer stripe-token" for h in ledger.headers)
    assert all("Idempotency-Key" not in h for h in ledger.headers)
    assert result["window"] == {"start": start, "end": NOW}
    assert result["previous_window"] == {"start": middle, "end": start}
    assert result["complete"] is True and "note" not in result
    usd = result["currencies"]["usd"]
    assert usd["current"]["charges"] == {"count": 150, "amount": 150_000}
    assert usd["previous"]["charges"] == {"count": 1, "amount": 5000}


def test_totals_and_change_per_currency():
    start = NOW - 30 * DAY
    rows = [
        txn("txn_1", "charge", 120_000, 3_510, NOW - 10),
        txn("txn_2", "payment", 30_000, 900, NOW - 20),
        txn("txn_3", "refund", -10_000, 0, NOW - 30),
        txn("txn_4", "payout", -50_000, 0, NOW - 40),  # not revenue: left out
        txn("txn_5", "charge", 9_000, 290, NOW - 50, currency="eur"),
        txn("txn_6", "charge", 100_000, 2_930, start - 10),
        txn("txn_7", "payment_refund", -4_000, 0, start - 20),
        txn("txn_8", "charge", 6_000, 204, start - 30, currency="eur"),
    ]
    result = run(Ledger(rows))

    usd = result["currencies"]["usd"]
    assert usd["current"] == {
        "charges": {"count": 2, "amount": 150_000},
        "refunds": {"count": 1, "amount": 10_000},
        "fees": 4_410,
        "net": 135_590,
    }
    assert usd["previous"] == {
        "charges": {"count": 1, "amount": 100_000},
        "refunds": {"count": 1, "amount": 4_000},
        "fees": 2_930,
        "net": 93_070,
    }
    assert usd["change"] == {
        "charges": {"amount": 50_000, "percent": 50.0},
        "net": {"amount": 42_520, "percent": 45.7},
    }
    eur = result["currencies"]["eur"]
    assert eur["change"] == {
        "charges": {"amount": 3_000, "percent": 50.0},
        "net": {"amount": 2_914, "percent": 50.3},
    }
    assert result["skipped"] == 1  # the payout
    assert "smallest unit" in result["coverage"]


def test_zero_previous_window_has_no_percent():
    rows = [txn("txn_1", "charge", 2_500, 103, NOW - 10)]
    usd = run(Ledger(rows))["currencies"]["usd"]
    assert usd["previous"] == {
        "charges": {"count": 0, "amount": 0},
        "refunds": {"count": 0, "amount": 0},
        "fees": 0,
        "net": 0,
    }
    assert usd["change"] == {
        "charges": {"amount": 2_500, "percent": None},
        "net": {"amount": 2_397, "percent": None},
    }


def test_paging_is_capped_per_window_and_says_so():
    ledger = Ledger([], always_more=True)
    result = run(ledger)
    assert len(ledger.queries) == 2 * stripe_tools.REVENUE_PAGES == 40
    assert result["complete"] is False
    assert result["note"] == (
        "Only the first 2000 balance transactions of each window were counted."
    )


def test_unexpected_rows_are_refused():
    class Bad(Ledger):
        def __call__(self, request):
            super().__call__(request)
            row = {**txn("txn_1", "charge", 100, 3, NOW - 10), "amount": "100"}
            return httpx.Response(200, json={"data": [row], "has_more": False})

    with pytest.raises(Denied, match="Unsupported Stripe response"):
        run(Bad([]))


def test_stripe_app_balance_permission_explains_revenue():
    manifest = json.loads(
        (Path(__file__).parents[1] / "integrations/stripe-buds/stripe-app.json").read_text()
    )
    permissions = {p["permission"]: p["purpose"] for p in manifest["permissions"]}
    assert "revenue" in permissions["balance_read"]
    # Sources (charges with customer details) are never expanded, so not requested.
    assert "balance_transaction_source_read" not in permissions


def test_negative_previous_window_has_no_percent():
    start = NOW - 30 * DAY
    rows = [
        txn("txn_1", "charge", 5_000, 0, NOW - 10),
        txn("txn_0", "refund", -10_000, 0, start - 10),  # previous window net is negative
    ]
    usd = run(Ledger(rows))["currencies"]["usd"]
    assert usd["previous"]["net"] == -10_000
    assert usd["change"] == {
        "charges": {"amount": 5_000, "percent": None},
        "net": {"amount": 15_000, "percent": None},
    }


def test_empty_page_that_claims_more_marks_the_window_incomplete():
    class Stuck(Ledger):
        def __call__(self, request):
            super().__call__(request)
            return httpx.Response(200, json={"object": "list", "data": [], "has_more": True})

    ledger = Stuck([])
    result = run(ledger)
    assert len(ledger.queries) == 2  # one request per window, no endless paging
    assert result["complete"] is False
    assert result["note"] == (
        "Only the first 2000 balance transactions of each window were counted."
    )


def test_coverage_names_what_is_left_out():
    coverage = run(Ledger([]))["coverage"].lower()
    assert "disputes" in coverage and "adjustments" in coverage
    assert "not included in net" in coverage
