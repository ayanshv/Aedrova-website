"""Supabase identity and Stripe operations stay on the server."""

import hashlib
import secrets
import time
from urllib.parse import urlencode

import httpx
import stripe
from sqlalchemy import text

from aedrova_site import promotion
from aedrova_site.policy import PLAN_NAMES, PLAN_POLICY
from aedrova_site.store import Denied, account_billing_key


class IdentityRejected(Denied):
    def __init__(self, *, unconfirmed=False):
        super().__init__("Could not verify your workspace. Sign in again or retry shortly.")
        self.unconfirmed = unconfirmed


class Identity:
    def __init__(self, config, *, transport=None):
        self.config = config
        self.client = httpx.Client(
            timeout=httpx.Timeout(15, connect=5, pool=5),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def close(self):
        self.client.close()

    def request(self, path, token="", *, method="GET", data=None):
        headers = {"apikey": self.config.supabase_key}
        if token:
            headers["Authorization"] = "Bearer " + token
        try:
            response = self.client.request(
                method,
                self.config.supabase_url + path,
                headers=headers,
                json=data,
            )
            response.raise_for_status()

            if response.status_code == 204:
                return None
            return response.json()
        except httpx.HTTPStatusError as exc:
            try:
                payload = exc.response.json()
            except ValueError:
                payload = None
            code = exc.response.headers.get("x-sb-error-code")
            if not code and isinstance(payload, dict):
                code = payload.get("error_code")
            raise IdentityRejected(unconfirmed=code == "email_not_confirmed") from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise Denied(
                "Could not verify your workspace. Sign in again or retry shortly."
            ) from exc

    def user(self, token):
        user = self.request("/auth/v1/user", token)
        if not user.get("id"):
            raise Denied("Sign in with Google to continue.")
        return user

    def workspaces(self, token):
        user = self.user(token)
        memberships = self.request(
            "/rest/v1/workspace_members?"
            + urlencode({"select": "workspace_id,role", "user_id": "eq." + user["id"]}),
            token,
        )
        spaces = self.request("/rest/v1/workspaces?select=id,name", token)
        result = [
            {**space, "role": member["role"]}
            for space in spaces
            for member in memberships
            if space["id"] == member["workspace_id"]
        ]

        if self.config.space_hierarchy_enabled or getattr(self, "hierarchy_available", False):
            for space in result:
                space.update(self.billing_context(token, space["id"]))
        return result

    def billing_context(self, token, workspace, *, user=None):
        """`user` is the result of require() for this same token and workspace, when the
        caller has just checked it; passing it saves repeating those two Supabase reads."""
        if user is None or "workspace_role" not in user:
            user = self.require(token, workspace)
        if not (self.config.space_hierarchy_enabled or getattr(self, "hierarchy_available", False)):
            return {
                "workspace": workspace,
                "billing_workspace": workspace,
                "billing_name": "",
                "parent_id": None,
                "user_id": user["id"],
            }
        context = self.request(
            "/rest/v1/rpc/space_billing_context",
            token,
            method="POST",
            data={"p_workspace": workspace},
        )
        if not isinstance(context, dict) or context.get("user_id") != user["id"]:
            raise Denied("Could not verify your Space's shared billing.")
        return context

    def require(self, token, workspace, *, billing=False):
        user = self.user(token)
        memberships = self.request(
            "/rest/v1/workspace_members?"
            + urlencode(
                {"select": "role", "workspace_id": "eq." + workspace, "user_id": "eq." + user["id"]}
            ),
            token,
        )
        if not memberships or (billing and memberships[0]["role"] not in {"owner", "admin"}):
            raise Denied(
                "Only an authorized workspace owner or admin can manage billing."
                if billing
                else "You no longer have access to this workspace."
            )
        # The membership role rides along so callers need no second lookup.
        return {**user, "workspace_role": memberships[0]["role"]}


class Payments:
    def __init__(self, config, store):
        self.config, self.store = config, store

    def checkout_branding(self):
        settings = {
            "display_name": "Aedrova",
            "background_color": "#F5F5F7",
            "button_color": "#0066CC",
            "border_style": "pill",
            "font_family": "default",
        }
        if self.config.stripe_icon_file:
            settings["icon"] = {"type": "file", "file": self.config.stripe_icon_file}
        return settings

    def checkout(self, workspace, plan, request_id, *, owner="", workspace_name="", owner_email=""):
        config = self.config
        personal = bool(owner and workspace == account_billing_key(owner))
        if config.personal_billing_enabled != personal:
            raise Denied("Checkout does not match the configured billing model.")
        if promotion.status()["active"] and (
            config.early_access_enabled or (config.checkout_enabled and not config.stripe_test_mode)
        ):
            raise Denied("Limited early access is free. No paid subscription was created.")
        if owner and not personal:
            with self.store.tx() as db:
                if self.store.billing_root(db, workspace, owner) != workspace:
                    raise Denied(
                        "Subspaces share their parent's team subscription. "
                        "No separate checkout was created."
                    )
        if not config.checkout_enabled or plan not in PLAN_POLICY or plan not in config.plans:
            raise Denied("Paid beta checkout is being prepared. No payment has been taken.")
        approved = config.plans[plan]
        coverage = "individual" if personal else "entire_team"
        price = stripe.Price.retrieve(approved["price_id"], api_key=config.stripe_key)
        if (
            not price.get("active")
            or price.get("unit_amount") != approved["amount_cents"]
            or price.get("currency") != "usd"
            or not price.get("recurring")
            or price["recurring"]["interval"] != approved["interval"]
            or price["recurring"].get("interval_count", 1) != 1
        ):
            raise Denied("The configured Stripe price does not match the published plan.")
        with self.store.tx() as db:
            existing = db.execute(
                text("SELECT customer FROM billing WHERE workspace=:w"), {"w": workspace}
            ).scalar()
        if existing and not existing.startswith("free:"):
            row = self.store.customer(workspace, existing)
        else:
            customer = stripe.Customer.create(
                name=workspace_name
                or ("Aedrova account" if personal else "Aedrova team workspace"),
                **({"email": owner_email} if owner_email else {}),
                metadata={"workspace": workspace, "coverage": coverage},
                idempotency_key="aedrova-customer-" + workspace,
                api_key=config.stripe_key,
            )
            if existing and existing.startswith("free:"):
                with self.store.tx() as db:
                    locked = self.store.billing_lock(db, workspace)
                    if locked["customer"].startswith("free:"):
                        db.execute(
                            text("UPDATE billing SET customer=:c WHERE workspace=:w"),
                            {"c": customer["id"], "w": workspace},
                        )
            row = self.store.customer(workspace, customer["id"])
        if owner:
            with self.store.tx() as db:
                self.store.billing_lock(db, workspace)
                db.execute(
                    text(
                        "UPDATE billing SET budget_owner=:u WHERE workspace=:w AND budget_owner=''"
                    ),
                    {"u": owner, "w": workspace},
                )
        if row["status"] in {"active", "trialing"} and row["plan"] != "free":
            raise Denied("This workspace already has a plan. Use Manage subscription.")
        if row["subscription"]:
            current = stripe.Subscription.retrieve(row["subscription"], api_key=config.stripe_key)
            if current.get("status") != "canceled":
                raise Denied("This workspace already has a subscription. Use Manage subscription.")
        identifier = hashlib.sha256((workspace + plan + request_id).encode()).hexdigest()
        checkout_expiry = int(time.time()) + 1800
        with self.store.tx() as db:
            locked = self.store.billing_lock(db, workspace)
            if locked["status"] == "active":
                raise Denied("This workspace already has a plan. Use Manage subscription.")

            prior = (
                db.execute(text("SELECT * FROM checkout WHERE id=:id"), {"id": identifier})
                .mappings()
                .first()
            )
            if prior:
                if prior["url"] and prior["expires"] > int(time.time()):
                    return prior["url"]
                if prior["expires"] <= int(time.time()):
                    raise Denied("Checkout expired. Start a new checkout.")

            waiting = db.execute(
                text("SELECT id FROM checkout WHERE workspace=:w AND expires>:now"),
                {"w": workspace, "now": int(time.time())},
            ).first()
            if waiting and not prior:
                raise Denied(
                    "A checkout is already open for this workspace. Finish "
                    "it or wait for it to expire."
                )
            if not prior:
                db.execute(
                    text("INSERT INTO checkout VALUES(:id,:w,:p,NULL,:expires)"),
                    {"id": identifier, "w": workspace, "p": plan, "expires": checkout_expiry},
                )
        parameters = dict(
            mode="subscription",
            branding_settings=self.checkout_branding(),
            customer=row["customer"],
            line_items=[{"price": approved["price_id"], "quantity": 1}],
            client_reference_id=workspace,
            metadata={"workspace": workspace, "plan": plan, "coverage": coverage},
            subscription_data={
                "metadata": {"workspace": workspace, "plan": plan, "coverage": coverage},
                "description": (
                    f"Aedrova {PLAN_NAMES[plan]} · Individual subscription"
                    if personal
                    else f"Aedrova {PLAN_NAMES[plan]} · {workspace_name or workspace}"
                ),
            },
            custom_text={
                "submit": {
                    "message": "This subscription is for your Aedrova account."
                    if personal
                    else "One subscription covers "
                    + (workspace_name or "your entire team")
                    + ". Additional member charges: $0."
                }
            },
            success_url=config.origin + "/welcome?session_id={CHECKOUT_SESSION_ID}",
            cancel_url=config.origin
            + "/account?"
            + urlencode(
                {"cancelled": "1", "plan": plan, **({} if personal else {"workspace": workspace})}
            ),
            expires_at=prior["expires"] if prior else checkout_expiry,
            allow_promotion_codes=False,
            idempotency_key="aedrova-checkout-" + identifier,
            api_key=config.stripe_key,
        )

        api_key = parameters.pop("api_key")
        parameters = self.store.checkout_parameters(identifier, parameters)
        session = stripe.checkout.Session.create(**parameters, api_key=api_key)
        with self.store.tx() as db:
            db.execute(
                text("UPDATE checkout SET url=:url,expires=:expires WHERE id=:id"),
                {"url": session["url"], "expires": session["expires_at"], "id": identifier},
            )
        return session["url"]

    def topup(self, workspace, request_id):
        if not self.config.checkout_enabled or not self.config.topup_price_id:
            raise Denied("Optional AI credits are not available yet. No payment taken.")
        balance = self.store.balance(workspace)
        if balance["status"] != "active" or balance["period_end"] <= int(time.time()):
            raise Denied("AI credits require an active workspace subscription.")
        price = stripe.Price.retrieve(self.config.topup_price_id, api_key=self.config.stripe_key)
        if (
            not price.get("active")
            or price.get("unit_amount") != 1000
            or price.get("currency") != "usd"
            or price.get("recurring")
        ):
            raise Denied("Optional AI credit pricing does not match the published offer.")
        with self.store.tx() as db:
            customer = self.store.billing_lock(db, workspace)["customer"]
        identifier = hashlib.sha256((workspace + "ai_credits" + request_id).encode()).hexdigest()
        with self.store.tx() as db:
            self.store.billing_lock(db, workspace)
            prior = (
                db.execute(text("SELECT * FROM checkout WHERE id=:id"), {"id": identifier})
                .mappings()
                .first()
            )
            if prior:
                if prior["url"] and prior["expires"] > int(time.time()):
                    return prior["url"]
                if prior["expires"] <= int(time.time()):
                    raise Denied("This AI credit checkout expired. Start a new checkout.")

            if (
                not prior
                and db.execute(
                    text("SELECT id FROM checkout WHERE workspace=:w AND expires>:now"),
                    {"w": workspace, "now": int(time.time())},
                ).first()
            ):
                raise Denied(
                    "A checkout is already open for this workspace. No additional purchase started."
                )
            checkout_expiry = prior["expires"] if prior else int(time.time()) + 1800
            if not prior:
                db.execute(
                    text("INSERT INTO checkout VALUES(:id,:w,'ai_credits',NULL,:expires)"),
                    {"id": identifier, "w": workspace, "expires": checkout_expiry},
                )
        parameters = dict(
            mode="payment",
            branding_settings=self.checkout_branding(),
            customer=customer,
            line_items=[{"price": self.config.topup_price_id, "quantity": 1}],
            metadata={"workspace": workspace, "kind": "ai_credits"},
            success_url=self.config.origin + "/account?credits=pending",
            cancel_url=self.config.origin + "/account?cancelled=1",
            expires_at=checkout_expiry,
            allow_promotion_codes=False,
            idempotency_key="aedrova-credit-"
            + hashlib.sha256((workspace + request_id).encode()).hexdigest(),
            api_key=self.config.stripe_key,
        )

        api_key = parameters.pop("api_key")
        parameters = self.store.checkout_parameters(identifier, parameters)
        session = stripe.checkout.Session.create(**parameters, api_key=api_key)
        with self.store.tx() as db:
            db.execute(
                text("UPDATE checkout SET url=:url,expires=:expires WHERE id=:id"),
                {"url": session["url"], "expires": session["expires_at"], "id": identifier},
            )
        return session["url"]

    def credit_webhook(self, event):
        item = event["data"]["object"]
        if event["type"] == "checkout.session.completed":
            current = stripe.checkout.Session.retrieve(
                item["id"], expand=["line_items"], api_key=self.config.stripe_key
            )
            if (
                current.get("mode") != "payment"
                or current.get("metadata", {}).get("kind") != "ai_credits"
            ):
                return
            lines = current.get("line_items", {}).get("data", [])
            if (
                current.get("payment_status") != "paid"
                or not self.config.topup_price_id
                or current.get("amount_total") != 1000
                or current.get("currency") != "usd"
                or len(lines) != 1
                or lines[0].get("quantity") != 1
                or lines[0]["price"]["id"] != self.config.topup_price_id
            ):
                raise Denied("AI credit payment is not a verified approved purchase.")
            workspace = current["metadata"].get("workspace", "")
            with self.store.tx() as db:
                if self.store.billing_lock(db, workspace)["customer"] != current.get("customer"):
                    raise Denied("AI credit payment does not belong to this workspace.")
            payment = current.get("payment_intent")
            if not isinstance(payment, str) or not payment.startswith("pi_"):
                raise Denied("AI credit payment has no verified payment identifier.")
            intent = stripe.PaymentIntent.retrieve(
                payment, expand=["latest_charge"], api_key=self.config.stripe_key
            )
            charge = intent.get("latest_charge") or {}
            if (
                intent.get("status") != "succeeded"
                or intent.get("amount_received") != 1000
                or intent.get("currency") != "usd"
                or not isinstance(charge, dict)
            ):
                raise Denied("AI credits await a completed payment.")
            refunded = charge.get("amount_refunded", 0)
            if charge.get("disputed"):
                refunded = 1000
            if refunded:
                self.store.reverse_credit(payment, refunded, 1000)
            self.store.grant_credit(current["id"], workspace, payment, 5_000_000)
        else:
            identifier = (
                item.get("charge") if event["type"].startswith("charge.dispute") else item["id"]
            )
            charge = stripe.Charge.retrieve(identifier, api_key=self.config.stripe_key)
            refunded = charge.get("amount_refunded", 0)
            if event["type"].startswith("charge.dispute"):
                refunded = charge["amount"]
            if (
                type(refunded) is not int
                or type(charge.get("amount")) is not int
                or charge["amount"] <= 0
                or refunded < 0
            ):
                raise Denied("Invalid credit reversal amount.")
            self.store.reverse_credit(charge.get("payment_intent", ""), refunded, charge["amount"])

            if refunded >= charge["amount"] and charge.get("invoice"):
                invoice = stripe.Invoice.retrieve(charge["invoice"], api_key=self.config.stripe_key)
                subscription = invoice.get("subscription") or invoice.get("parent", {}).get(
                    "subscription_details", {}
                ).get("subscription")
                if subscription:
                    current = stripe.Subscription.retrieve(
                        subscription, api_key=self.config.stripe_key
                    )
                    workspace = current.get("metadata", {}).get("workspace", "")
                    with self.store.tx() as db:
                        row = self.store.billing_lock(db, workspace)
                        if row["customer"] != charge.get("customer"):
                            raise Denied("Refund does not belong to this workspace.")
                        if row["subscription"] == subscription:
                            db.execute(
                                text("""INSERT INTO billing_holds(workspace,period)
                                VALUES(:w,:p) ON CONFLICT(workspace) DO UPDATE SET
                                period=CASE WHEN excluded.period>billing_holds.period
                                THEN excluded.period ELSE billing_holds.period END"""),
                                {"w": workspace, "p": row["period_start"]},
                            )
                            db.execute(
                                text("UPDATE billing SET status='inactive' WHERE workspace=:w"),
                                {"w": workspace},
                            )

    def portal(self, workspace):
        if not self.config.stripe_key:
            raise Denied("Subscription management is not configured yet.")
        with self.store.tx() as db:
            row = self.store.billing_lock(db, workspace)
            customer = row["customer"]
        if customer.startswith("free:"):
            raise Denied("Free has no payment subscription to manage.")
        result = stripe.billing_portal.Session.create(
            customer=customer,
            return_url=self.config.origin
            + "/account"
            + (
                ""
                if workspace.startswith("account:")
                else "?" + urlencode({"workspace": workspace})
            ),
            api_key=self.config.stripe_key,
            **(
                {"configuration": self.config.stripe_portal_configuration}
                if self.config.stripe_portal_configuration
                else {}
            ),
        )
        return result["url"]

    def webhook(self, payload, signature):
        if not self.config.webhook_secret:
            raise Denied("Webhook verification is not configured.")
        event = stripe.Webhook.construct_event(payload, signature, self.config.webhook_secret)
        if self.config.stripe_test_mode and event.get("livemode") is not False:
            raise Denied("Live events cannot activate sandbox billing.")
        if (
            self.config.stripe_key.startswith(("sk_live_", "rk_live_"))
            and event.get("livemode") is not True
        ):
            raise Denied("Test events cannot activate live billing.")
        kind = event["type"]
        if kind in {"checkout.session.completed", "charge.refunded", "charge.dispute.created"}:
            self.credit_webhook(event)
            return
        if kind not in {
            "invoice.paid",
            "invoice.payment_failed",
            "customer.subscription.updated",
            "customer.subscription.deleted",
            "customer.subscription.created",
        }:
            return
        item = event["data"]["object"]
        if kind.startswith("invoice."):
            subscription = item.get("subscription") or item.get("parent", {}).get(
                "subscription_details", {}
            ).get("subscription")
        else:
            subscription = item["id"]
        if not subscription:
            return

        current = stripe.Subscription.retrieve(
            subscription, expand=["latest_invoice"], api_key=self.config.stripe_key
        )
        metadata = current.get("metadata", {})
        if metadata.get("workspace", "").startswith("account:") and (
            metadata.get("coverage") != "individual" or not self.config.personal_billing_enabled
        ):
            raise Denied("Subscription does not match individual account billing.")
        plan = metadata.get("plan")
        if plan not in self.config.plans:
            raise Denied("Subscription uses an unknown plan.")
        approved = self.config.plans[plan]
        lines = current["items"]["data"]
        if (
            len(lines) != 1
            or lines[0]["price"]["id"] != approved["price_id"]
            or lines[0].get("quantity", 1) != 1
        ):
            raise Denied("Subscription pricing does not match an approved plan.")
        invoice = current.get("latest_invoice") or {}

        paid = isinstance(invoice, dict) and (
            invoice.get("status") == "paid" or invoice.get("paid") is True
        )
        status = current["status"] if paid and current["status"] == "active" else "inactive"
        start = lines[0].get("current_period_start", current.get("current_period_start", 0))
        end = lines[0].get("current_period_end", current.get("current_period_end", 0))
        with self.store.tx() as db:
            row = self.store.billing_lock(db, metadata.get("workspace", ""))
            if row["customer"] != current["customer"]:
                raise Denied("Subscription does not belong to this workspace.")
            if (
                row["subscription"]
                and row["subscription"] != subscription
                and row["status"] == "active"
            ):
                raise Denied("A different workspace subscription is already active.")

        def fingerprint(value):
            invoice = value.get("latest_invoice") or {}
            return (
                value.get("status"),
                value.get("metadata"),
                value.get("items"),
                invoice.get("id"),
                invoice.get("paid"),
                invoice.get("status"),
            )

        expected_state = fingerprint(current)

        def recheck():

            latest = stripe.Subscription.retrieve(
                subscription, expand=["latest_invoice"], api_key=self.config.stripe_key
            )
            if fingerprint(latest) != expected_state:
                raise Denied("Subscription changed during validation. Retry this signed event.")

        self.store.subscription(
            event["id"],
            current["customer"],
            subscription,
            plan,
            status,
            start,
            end,
            approved,
            recheck=recheck,
        )


def random_token():
    return secrets.token_urlsafe(32)
