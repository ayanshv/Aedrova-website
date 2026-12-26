"""Pre-release sandbox checkout: no real charges, no return-page entitlement bypass."""

import json
import time

import pytest
import stripe
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from test_billing import sign

from aedrova_site.app import create_app
from aedrova_site.config import Config
from aedrova_site.policy import PLAN_POLICY
from aedrova_site.store import Denied, account_billing_key


def sandbox(tmp_path, **overrides):
    values = dict(
        database=f"sqlite:///{tmp_path / 'sandbox.sqlite3'}",
        encryption_key=Fernet.generate_key().decode(),
        stripe_key="sk_test_fixture",
        stripe_icon_file="file_test_icon",
        webhook_secret="whsec_fixture",
        stripe_test_mode=True,
        checkout_enabled=True,
        plans={
            name: {**policy, "price_id": "price_" + name} for name, policy in PLAN_POLICY.items()
        },
    )
    values.update(overrides)
    return Config(**values)


@pytest.fixture
def client(tmp_path, monkeypatch):
    app = create_app(sandbox(tmp_path))
    store = app.state.store
    store.customer("space-a", "cus_a")
    store.session("browser", {"access_token": "access", "csrf": "csrf"})

    def user(token):
        if token != "access":
            raise Denied("Sign in again.")
        return {"id": "user-a"}

    def require(token, workspace, *, billing=False):
        user(token)
        if workspace != "space-a":
            raise Denied("Workspace access denied.")
        return {"id": "user-a"}

    app.state.identity.workspaces = lambda token: [
        {"id": "space-a", "name": "Acme", "role": "owner"}
    ]
    app.state.identity.user = user
    app.state.identity.require = require
    monkeypatch.setattr(
        "stripe.Price.retrieve",
        lambda identifier, **kw: {
            "active": True,
            "livemode": False,
            "currency": "usd",
            "unit_amount": PLAN_POLICY[identifier.removeprefix("price_")]["amount_cents"],
            "recurring": {
                "interval": PLAN_POLICY[identifier.removeprefix("price_")]["interval"],
                "interval_count": 1,
            },
        },
    )
    with TestClient(app) as value:
        value.cookies.set("aedrova_session", "browser")
        yield value
    store.engine.dispose()


def body(plan="pro_monthly"):
    return {"workspace": "space-a", "plan": plan, "request_id": "checkout-request-00001"}


def test_sandbox_precedes_release_without_enabling_real_ai(tmp_path):
    config = sandbox(tmp_path)
    config.validate()
    assert not config.gateway_enabled and not config.release_ready
    for values, message in [
        ({"stripe_key": "sk_live_not_allowed"}, "test secret"),
        ({"production": True}, "HTTPS"),
        ({"encryption_key": ""}, "Checkout requires"),
    ]:
        with pytest.raises(ValueError, match=message):
            sandbox(tmp_path, **values).validate()


def test_test_keys_without_sandbox_cannot_open_checkout(tmp_path):
    with pytest.raises(ValueError, match="Checkout requires"):
        sandbox(tmp_path, stripe_test_mode=False).validate()


@pytest.mark.parametrize(
    "plan,amount,interval",
    [
        ("pro_monthly", 1500, "month"),
        ("pro_annual", 14400, "year"),
        ("power_monthly", 3000, "month"),
        ("power_annual", 28800, "year"),
    ],
)
def test_plan_checkout_repeats_same_session_and_preserves_cancel_context(
    client, monkeypatch, plan, amount, interval
):
    calls = []

    def create(**kw):
        calls.append(kw)
        return {"url": "https://checkout.stripe.com/c/pay/test", "expires_at": kw["expires_at"]}

    monkeypatch.setattr("stripe.checkout.Session.create", create)
    for _ in range(2):
        response = client.post("/api/checkout", json=body(plan), headers={"x-csrf-token": "csrf"})
        assert response.status_code == 200
    assert len(calls) == 1
    assert calls[0]["line_items"] == [{"price": "price_" + plan, "quantity": 1}]
    assert calls[0]["mode"] == "subscription"
    assert calls[0]["branding_settings"] == {
        "display_name": "Aedrova",
        "background_color": "#F5F5F7",
        "button_color": "#0066CC",
        "border_style": "pill",
        "font_family": "default",
        "icon": {"type": "file", "file": "file_test_icon"},
    }
    assert (
        "plan=" + plan in calls[0]["cancel_url"] and "workspace=space-a" in calls[0]["cancel_url"]
    )
    assert client.app.state.store.balance("space-a")["status"] == "pending"


def test_uncertain_checkout_retry_reuses_all_stripe_parameters(client, monkeypatch):
    calls = []

    def create(**kw):
        calls.append(kw)
        if len(calls) == 1:
            raise stripe.APIConnectionError("synthetic connection failure")
        return {"url": "https://checkout.stripe.com/c/pay/test", "expires_at": kw["expires_at"]}

    monkeypatch.setattr("stripe.checkout.Session.create", create)
    first = client.post("/api/checkout", json=body(), headers={"x-csrf-token": "csrf"})
    assert first.status_code == 503
    other = {**body(), "request_id": "different-request-00001"}
    assert (
        client.post("/api/checkout", json=other, headers={"x-csrf-token": "csrf"}).status_code
        == 403
    )
    assert (
        client.post("/api/checkout", json=body(), headers={"x-csrf-token": "csrf"}).status_code
        == 200
    )
    assert calls[0] == calls[1]


def test_checkout_requires_csrf_membership_and_approved_plan(client, monkeypatch):
    monkeypatch.setattr("stripe.checkout.Session.create", lambda **kw: pytest.fail("No purchase"))
    assert client.post("/api/checkout", json=body()).status_code == 403
    assert (
        client.post(
            "/api/checkout", json={**body(), "workspace": "other"}, headers={"x-csrf-token": "csrf"}
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/checkout", json=body("free"), headers={"x-csrf-token": "csrf"}
        ).status_code
        == 403
    )


def test_one_time_or_mispriced_price_fails_closed(client, monkeypatch):
    monkeypatch.setattr(
        "stripe.Price.retrieve",
        lambda *a, **kw: {
            "active": True,
            "unit_amount": 1000,
            "currency": "usd",
            "recurring": None,
        },
    )
    assert (
        client.post("/api/checkout", json=body(), headers={"x-csrf-token": "csrf"}).status_code
        == 403
    )


def test_return_page_never_grants_entitlement_and_rejects_foreign_session(client, monkeypatch):
    current = {
        "metadata": {"workspace": "space-a"},
        "customer": "cus_a",
        "mode": "subscription",
        "livemode": False,
        "payment_status": "paid",
        "status": "complete",
    }
    monkeypatch.setattr("stripe.checkout.Session.retrieve", lambda *a, **kw: current)
    response = client.get("/api/checkout/status?session_id=cs_test_return0001")
    assert response.status_code == 200 and response.json()["billing_status"] == "pending"
    assert client.app.state.store.balance("space-a")["status"] == "pending"
    current["metadata"]["workspace"] = "foreign"
    assert client.get("/api/checkout/status?session_id=cs_test_return0001").status_code == 403
    current["metadata"]["workspace"] = "space-a"
    current["customer"] = "cus_other"
    assert client.get("/api/checkout/status?session_id=cs_test_return0001").status_code == 403
    current["customer"] = "cus_a"
    current["livemode"] = True
    assert client.get("/api/checkout/status?session_id=cs_test_return0001").status_code == 403


def test_individual_checkout_uses_signed_in_account_without_workspace_roles(client, monkeypatch):
    state = client.app.state
    state.config.personal_billing_enabled = True
    account = account_billing_key("user-a")
    state.store.customer(account, "cus_individual")
    monkeypatch.setattr(state.identity, "require", lambda *a, **kw: pytest.fail("Workspace check"))
    calls = []

    def create(**kw):
        calls.append(kw)
        return {
            "url": "https://checkout.stripe.com/c/pay/test",
            "expires_at": kw["expires_at"],
        }

    monkeypatch.setattr("stripe.checkout.Session.create", create)
    order = {"plan": "power_annual", "request_id": "personal-checkout-test"}
    headers = {"x-csrf-token": "csrf"}
    assert client.post("/api/checkout", json=order).status_code == 403
    assert (
        client.post(
            "/api/checkout", json={**order, "workspace": "space-a"}, headers=headers
        ).status_code
        == 403
    )
    for _ in range(2):
        assert client.post("/api/checkout", json=order, headers=headers).status_code == 200
    assert len(calls) == 1
    assert calls[0]["line_items"] == [{"price": "price_power_annual", "quantity": 1}]
    assert calls[0]["customer"] == "cus_individual"
    assert calls[0]["subscription_data"]["metadata"] == {
        "workspace": account,
        "plan": "power_annual",
        "coverage": "individual",
    }
    assert "workspace=" not in calls[0]["cancel_url"]

    checkout = {
        "metadata": calls[0]["metadata"],
        "customer": "cus_individual",
        "mode": "subscription",
        "livemode": False,
        "payment_status": "paid",
        "status": "complete",
    }
    monkeypatch.setattr("stripe.checkout.Session.retrieve", lambda *a, **kw: checkout)
    response = client.get("/api/checkout/status?session_id=cs_test_individual0001")
    assert response.status_code == 200
    assert response.json()["billing_status"] == "pending"
    assert "workspace" not in response.json()
    monkeypatch.setattr(state.identity, "user", lambda token: {"id": "user-b"})
    assert client.get("/api/checkout/status?session_id=cs_test_individual0001").status_code == 403
    assert client.get("/api/billing/account").json() == {
        "status": "no_plan",
        "has_billing": False,
    }
    assert client.post("/api/billing/account/portal", json={}, headers=headers).status_code == 403


def test_individual_paid_ai_is_shared_across_the_buyers_workspaces_only(client, monkeypatch):
    state = client.app.state
    state.config.personal_billing_enabled = True
    store = state.store
    account = account_billing_key("user-a")
    store.customer(account, "cus_individual")
    now = int(time.time())
    subscription = {
        "metadata": {"workspace": account, "plan": "pro_monthly", "coverage": "individual"},
        "customer": "cus_individual",
        "status": "active",
        "latest_invoice": {"status": "paid"},
        "items": {
            "data": [
                {
                    "price": {"id": "price_pro_monthly"},
                    "quantity": 1,
                    "current_period_start": now - 60,
                    "current_period_end": now + 30 * 24 * 3600,
                }
            ]
        },
    }
    monkeypatch.setattr("stripe.Subscription.retrieve", lambda *a, **kw: subscription)

    def deliver(identifier, kind):
        payload = json.dumps(
            {
                "id": identifier,
                "livemode": False,
                "type": kind,
                "data": {"object": {"id": "sub_individual", "subscription": "sub_individual"}},
            }
        ).encode()
        return client.post(
            "/stripe/webhook",
            content=payload,
            headers={"stripe-signature": sign(payload, "whsec_fixture")},
        )

    assert deliver("evt_personal_paid", "invoice.paid").status_code == 200
    assert deliver("evt_personal_paid", "invoice.paid").status_code == 200
    assert client.get("/api/billing/account").json()["status"] == "active"
    assert client.get("/api/balance/space-a").json()["personal"] is True
    assert store.member_balance("space-a", "user-b")["personal"] is False
    run = store.run(store.create_run("user-a", "space-one", "codex", "personal-run-1")["token"])
    assert run["workspace"] == "space-one" and run["billing_workspace"] == account
    reservation, _ = store.reserve(run, "first-chat", 10_000)
    store.settle(reservation, 10_000)
    assert store.member_balance("space-two", "user-a")["monthly_spent"] == 10_000
    with pytest.raises(Denied):
        store.create_run("user-b", "space-one", "codex", "personal-run-2")
    with pytest.raises(Denied, match="concurrent"):
        store.create_run("user-a", "space-two", "codex", "personal-run-3")

    subscription["status"] = "canceled"
    assert deliver("evt_personal_canceled", "customer.subscription.deleted").status_code == 200
    assert client.get("/api/billing/account").json()["status"] == "inactive"
    with pytest.raises(Denied, match="not active"):
        store.reserve(run, "second-chat", 10_000)


@pytest.mark.parametrize("plan", list(PLAN_POLICY))
@pytest.mark.parametrize(
    "invoice, expected_status",
    [
        ({"paid": True}, "active"),
        ({"status": "paid"}, "active"),
        ({"status": "open"}, "inactive"),
        ({"status": "uncollectible"}, "inactive"),
    ],
)
def test_signed_webhook_uses_paid_invoice_and_rejects_live_events(
    client, monkeypatch, invoice, expected_status, plan
):
    current = {
        "metadata": {"workspace": "space-a", "plan": plan},
        "customer": "cus_a",
        "status": "active",
        "latest_invoice": invoice,
        "items": {
            "data": [
                {
                    "price": {"id": "price_" + plan},
                    "quantity": 1,
                    "current_period_start": 100,
                    "current_period_end": int(time.time()) + 3600,
                }
            ]
        },
    }
    monkeypatch.setattr("stripe.Subscription.retrieve", lambda *a, **kw: current)
    event = {
        "id": "evt_sandbox",
        "livemode": False,
        "type": "invoice.paid",
        "data": {"object": {"subscription": "sub_test"}},
    }

    def send():
        payload = json.dumps(event).encode()
        return client.post(
            "/stripe/webhook",
            content=payload,
            headers={"stripe-signature": sign(payload, "whsec_fixture")},
        )

    assert send().status_code == 200 and send().status_code == 200
    balance = client.app.state.store.balance("space-a")
    assert balance["plan"] == ("monthly" if plan.startswith("pro_") else "annual")
    assert balance["allowance"] == PLAN_POLICY[plan]["allowance_microusd"]
    assert balance["status"] == expected_status
    event["livemode"] = True
    event["id"] = "evt_live"
    assert send().status_code == 400
    assert client.app.state.config.gateway_enabled is False


def test_google_oauth_remembers_selected_plan_on_server(client, monkeypatch):
    client.get("/auth/google?plan=power_annual", follow_redirects=False)
    state = client.cookies.get("aedrova_oauth")
    assert client.app.state.store.session(state)["plan"] == "power_annual"
    monkeypatch.setattr(
        client.app.state.identity, "request", lambda *a, **kw: {"access_token": "access"}
    )
    response = client.get("/auth/callback?code=test_code", follow_redirects=False)
    assert response.headers["location"] == "/account?plan=power_annual"


def test_subscription_failure_routes_to_management_instead_of_double_subscription(
    client, monkeypatch
):
    store = client.app.state.store
    store.subscription(
        "evt_inactive",
        "cus_a",
        "sub_existing",
        "pro_monthly",
        "inactive",
        100,
        int(time.time()) + 3600,
        PLAN_POLICY["pro_monthly"],
    )
    monkeypatch.setattr("stripe.Subscription.retrieve", lambda *a, **kw: {"status": "past_due"})
    monkeypatch.setattr("stripe.checkout.Session.create", lambda **kw: pytest.fail("No duplicate"))
    assert (
        client.post("/api/checkout", json=body(), headers={"x-csrf-token": "csrf"}).status_code
        == 403
    )


def test_explicit_portal_configuration_and_workspace_return(client, monkeypatch):
    client.app.state.config.stripe_portal_configuration = "bpc_test_portal"
    calls = []

    def create(**kw):
        calls.append(kw)
        return {"url": "https://billing.stripe.com/p/session/test"}

    monkeypatch.setattr("stripe.billing_portal.Session.create", create)
    response = client.post("/api/portal/space-a", json={}, headers={"x-csrf-token": "csrf"})
    assert response.status_code == 200
    assert calls[0]["configuration"] == "bpc_test_portal"
    assert calls[0]["customer"] == "cus_a"
    assert calls[0]["return_url"].endswith("/account?workspace=space-a")


def test_provisioner_only_creates_approved_test_prices_and_reuses_lookup(tmp_path, monkeypatch):
    from scripts.setup_stripe import provision

    calls = []
    monkeypatch.setattr("stripe.Product.create", lambda **kw: {"id": "prod_fixture"})
    monkeypatch.setattr(
        "stripe.Product.retrieve",
        lambda *a, **kw: {"id": "prod_fixture", "metadata": {"application": "aedrova"}},
    )
    monkeypatch.setattr("stripe.Product.modify", lambda *a, **kw: {"id": "prod_fixture"})
    renames = []
    monkeypatch.setattr(
        "stripe.Price.modify", lambda identifier, **kw: renames.append((identifier, kw["nickname"]))
    )

    def listing(**kw):
        if "power_annual" in kw["lookup_keys"][0]:
            return {
                "data": [
                    {
                        "id": "price_power_annual",
                        "product": "prod_fixture",
                        "livemode": False,
                        "active": True,
                        "unit_amount": 28800,
                        "currency": "usd",
                        "recurring": {"interval": "year", "interval_count": 1},
                    }
                ]
            }
        return {"data": []}

    monkeypatch.setattr("stripe.Price.list", listing)

    def create(**kw):
        calls.append(kw)
        return {
            "id": "price_pro_monthly",
            "product": "prod_fixture",
            "livemode": False,
            "active": True,
            "unit_amount": kw["unit_amount"],
            "currency": kw["currency"],
            "recurring": kw["recurring"],
        }

    monkeypatch.setattr("stripe.Price.create", create)
    output = tmp_path / "plans.json"
    provision(Config(stripe_key="sk_test_fixture"), output)
    data = json.loads(output.read_text())
    assert data["power_annual"]["price_id"] == "price_power_annual"
    assert data["pro_monthly"]["amount_cents"] == 1500 and len(calls) == 3
    assert calls[0]["recurring"] == {"interval": "month", "interval_count": 1}
    assert renames == [("price_power_annual", "Aedrova Teams · per person")]
    with pytest.raises(ValueError, match="Only Stripe test"):
        provision(Config(stripe_key="sk_live_fixture"), output)


@pytest.mark.parametrize("individual_billing", [False, True])
def test_the_balance_shows_the_plan_that_a_run_is_charged_to(client, individual_billing):
    """A paid person's work is charged to their own plan, so that is the plan to show."""
    store = client.app.state.store
    client.app.state.config.personal_billing_enabled = individual_billing
    store.personal_billing_enabled = individual_billing
    now = int(time.time())
    store.customer("space-a", "cus_a")
    before = client.get("/api/balance/space-a").json()
    assert not before.get("personal")
    account = account_billing_key("user-a")
    store.customer(account, "cus_individual")
    store.subscription(
        "evt_seat", "cus_individual", "sub_seat", "pro_monthly", "active",
        now - 60, now + 30 * 24 * 3600, PLAN_POLICY["pro_monthly"],
    )  # fmt: skip

    run = store.run(store.create_run("user-a", "space-a", "codex", "seat-run-1")["token"])
    reservation, _ = store.reserve(run, "first", 10_000)
    store.settle(reservation, 10_000)

    shown = client.get("/api/balance/space-a").json()
    assert run["billing_workspace"] == account
    assert (shown["plan"], shown["personal"]) == ("monthly", True)
    assert shown["monthly_spent"] == 10_000
