"""Weekly and five-hour AI allowances, and the margin they must preserve."""

import time

import pytest

from aedrova_site import budgets
from aedrova_site.policy import LEGACY_PLAN_POLICY, PLAN_POLICY, PLAN_TIERS, USAGE_POLICY
from aedrova_site.store import Denied, Store
from aedrova_site.store_errors import BudgetDenied, BudgetExhausted, ShortOfBudget

# Retail price per person, per month on annual billing (the weaker case), from the real plan
# table, and the configured model's provider rates in dollars per million tokens
# (config/models.openai.json).
PRICE = {
    tier: PLAN_POLICY[f"{name}_annual"]["amount_cents"] / 100 / 12
    for tier, name in (("monthly", "pro"), ("annual", "power"))
}
STRIPE = {
    tier: (0.029 * PLAN_POLICY[f"{name}_annual"]["amount_cents"] / 100 + 0.30) / 12
    for tier, name in (("monthly", "pro"), ("annual", "power"))
}
RATES = {"input": 1.75, "cached": 0.175, "output": 14.0}
WEEKS_PER_MONTH = 52 / 12


def blended_dollars_per_million():
    """92% input (75% cached) and 8% output: a typical coding-agent mix."""
    input_cost = 0.25 * RATES["input"] + 0.75 * RATES["cached"]
    return 0.92 * input_cost + 0.08 * RATES["output"]


@pytest.mark.parametrize("plan", ["monthly", "annual"])
def test_paid_plans_stay_profitable_even_when_every_week_is_used_to_the_cap(plan):
    policy = USAGE_POLICY[plan]
    worst_case = policy["weekly_budget"] / 1_000_000 * WEEKS_PER_MONTH
    worst_case = min(worst_case, policy["budget"] / 1_000_000)  # the monthly backstop
    net = PRICE[plan] - STRIPE[plan]
    margin = (net - worst_case) / net
    assert margin >= 0.24, f"{plan}: worst-case gross margin is only {margin:.0%}"


def test_windows_are_ordered_so_a_burst_cannot_exceed_the_week_or_the_month():
    for plan, policy in USAGE_POLICY.items():
        assert 0 < policy["five_hour_budget"] < policy["weekly_budget"] <= policy["budget"], plan
    for key in ("five_hour_budget", "weekly_budget", "budget"):
        tiers = [USAGE_POLICY[name][key] for name in ("free", "monthly", "annual")]
        assert tiers == sorted(tiers) and len(set(tiers)) == 3


def test_tokens_per_window_match_the_published_figures():
    price = blended_dollars_per_million()

    def tokens(plan, key):
        return USAGE_POLICY[plan][key] / price

    assert 1_150_000 < tokens("monthly", "weekly_budget") < 1_250_000
    assert 470_000 < tokens("monthly", "five_hour_budget") < 500_000
    assert 2_300_000 < tokens("annual", "weekly_budget") < 2_500_000
    assert 940_000 < tokens("annual", "five_hour_budget") < 1_000_000


def test_published_prices_are_the_ones_the_margin_is_built_on():
    assert PRICE == {"monthly": 12.0, "annual": 24.0}
    assert PLAN_POLICY["pro_monthly"]["amount_cents"] == 1500
    assert PLAN_POLICY["power_monthly"]["amount_cents"] == 3000


def test_plan_allowances_agree_with_the_usage_policy():
    for key, tier in PLAN_TIERS.items():
        years = 12 if PLAN_POLICY[key]["interval"] == "year" else 1
        assert PLAN_POLICY[key]["allowance_microusd"] == USAGE_POLICY[tier]["budget"] * years


@pytest.fixture
def ledger(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'windows.sqlite'}", free_enabled=True)
    yield store
    store.engine.dispose()


def pro(ledger):
    ledger.customer("one", "cus_one")
    now = int(time.time())
    ledger.subscription(
        "evt",
        "cus_one",
        "sub",
        "monthly",
        "active",
        now,
        now + 30 * 86400,
        LEGACY_PLAN_POLICY["monthly"],
    )
    return ledger.run(ledger.create_run("owner", "one", "codex", "key")["token"])


def test_five_hour_window_pauses_work_before_the_week_is_used(ledger):
    run = pro(ledger)
    five = USAGE_POLICY["monthly"]["five_hour_budget"]
    identifier, _ = ledger.reserve(run, "burst", five)
    ledger.settle(identifier, five, b"done")
    with pytest.raises(Denied, match="five-hour"):
        ledger.reserve(run, "more", 2)
    balance = ledger.balance("one")
    assert balance["five_hour_spent"] == five
    assert balance["weekly_spent"] == five
    assert balance["five_hour_reset_at"] > time.time()


def test_weekly_window_pauses_work_after_five_hour_capacity_returns(ledger, monkeypatch):
    run = pro(ledger)
    weekly = USAGE_POLICY["monthly"]["weekly_budget"]
    five = USAGE_POLICY["monthly"]["five_hour_budget"]
    sessions = weekly // five
    base = int(time.time())
    clock = {"now": base}
    monkeypatch.setattr(time, "time", lambda: clock["now"])
    ledger.end_run(run["id"], "owner")

    def fresh(key):
        return ledger.run(ledger.create_run("owner", "one", "codex", key)["token"])

    for index in range(sessions):
        run = fresh(f"session-{index}")
        identifier, _ = ledger.reserve(run, f"session-{index}", five)
        ledger.settle(identifier, five, b"done")
        ledger.end_run(run["id"], "owner")
        clock["now"] += 6 * 3600  # the five-hour window has cleared
    last = fresh("last")
    remainder = weekly - sessions * five
    if remainder:
        identifier, _ = ledger.reserve(last, "remainder", remainder)
        ledger.settle(identifier, remainder, b"done")
        clock["now"] += 6 * 3600
        last = fresh("last-after")
    with pytest.raises(Denied, match="Weekly AI allowance"):
        ledger.reserve(last, "one-too-many", 1)
    balance = ledger.balance("one")
    assert balance["weekly_budget"] == weekly
    assert balance["weekly_reset_at"] > clock["now"] - 6 * 3600


def test_usage_ages_out_after_a_week(ledger, monkeypatch):
    run = pro(ledger)
    five = USAGE_POLICY["monthly"]["five_hour_budget"]
    start = int(time.time())
    clock = {"now": start}
    monkeypatch.setattr(time, "time", lambda: clock["now"])
    identifier, _ = ledger.reserve(run, "old", five)
    ledger.settle(identifier, five, b"done")
    clock["now"] = start + 8 * 86400
    assert ledger.balance("one")["weekly_spent"] == 0
    assert budgets.window_reset(ledger.engine.connect(), "one", budgets.WEEK) == 0


def test_a_worst_case_reservation_larger_than_the_window_does_not_block_an_empty_window(ledger):
    """The meter said 91% left but a request was refused: its worst-case hold (input bound,
    full output and five hosted searches) was bigger than the whole five-hour window."""
    run = pro(ledger)
    five = USAGE_POLICY["monthly"]["five_hour_budget"]
    identifier, _ = ledger.reserve(run, "big-hold", five + 50_000)
    ledger.settle(identifier, 20_000, b"done")  # what it really cost
    balance = ledger.balance("one")
    assert balance["five_hour_spent"] == 20_000
    identifier, _ = ledger.reserve(run, "next", five + 50_000)  # still 97% left: allowed
    ledger.settle(identifier, 5_000, b"done")


def test_the_window_pauses_work_only_when_the_meter_reaches_zero(ledger):
    run = pro(ledger)
    five = USAGE_POLICY["monthly"]["five_hour_budget"]
    identifier, _ = ledger.reserve(run, "fill", five)
    ledger.settle(identifier, five, b"done")
    with pytest.raises(Denied, match="five-hour"):
        ledger.reserve(run, "after", 1)


# Each case keeps one real Free window and widens the other to the monthly budget, so the
# window under test is the only limit that can decide.
FREE_WINDOWS = pytest.mark.parametrize(
    ("window", "other", "refusal"),
    [
        ("five_hour", "weekly", "Shared five-hour AI capacity"),
        ("weekly", "five_hour", "Weekly AI allowance"),
    ],
)


def free(ledger, other):
    ledger.usage_policy["free"][f"{other}_budget"] = USAGE_POLICY["free"]["budget"]
    ledger.activate_free("owner", "one")
    return ledger.run(ledger.create_run("owner", "one", "codex", "key")["token"])


@FREE_WINDOWS
def test_a_lone_free_request_larger_than_a_mostly_unused_window_is_allowed(
    ledger, window, other, refusal
):
    run = free(ledger, other)
    hold = USAGE_POLICY["free"][f"{window}_budget"] + 50_000
    identifier, _ = ledger.reserve(run, "earlier", 20_000)
    ledger.settle(identifier, 20_000, b"done")
    # Neither the other window nor the month is near its limit, even counting the whole hold.
    assert 20_000 + hold < USAGE_POLICY["free"]["budget"]
    identifier, _ = ledger.reserve(run, "big-hold", hold)
    ledger.settle(identifier, 5_000, b"done")
    assert ledger.balance("one")[f"{window}_spent"] == 25_000


@FREE_WINDOWS
def test_a_lone_free_request_is_refused_once_the_window_is_used_up(ledger, window, other, refusal):
    run = free(ledger, other)
    budget = USAGE_POLICY["free"][f"{window}_budget"]
    identifier, _ = ledger.reserve(run, "nearly", budget - 1)
    ledger.settle(identifier, budget - 1, b"done")
    identifier, _ = ledger.reserve(run, "last", 1)  # one micro-dollar left: still allowed
    ledger.settle(identifier, 1, b"done")
    with pytest.raises(BudgetDenied, match=refusal):
        ledger.reserve(run, "after", 1)
    assert ledger.balance("one")[f"{window}_spent"] == budget


def test_limit_refusals_are_typed(ledger):
    run = pro(ledger)
    # One request larger than what remains: short, not used up.
    with pytest.raises(ShortOfBudget, match="Not enough included AI remains"):
        ledger.reserve(run, "huge", USAGE_POLICY["monthly"]["budget"] + 1)
    five = USAGE_POLICY["monthly"]["five_hour_budget"]
    identifier, _ = ledger.reserve(run, "burst", five)
    ledger.settle(identifier, five, b"done")
    with pytest.raises(BudgetExhausted) as caught:
        ledger.reserve(run, "more", 2)
    assert isinstance(caught.value, BudgetDenied) and isinstance(caught.value, Denied)
    assert not isinstance(caught.value, ShortOfBudget)
    assert not issubclass(ShortOfBudget, BudgetExhausted)
