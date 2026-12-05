"""Stripe coupon, draft invoice and refund actions on the connected account.

The host is fixed and the account is the grant's: the Stripe App token can act only on the
account that installed it. Every POST carries ``Idempotency-Key`` (the worker's key, or a
per-item key derived from it), so a repeated call within Stripe's 24-hour window returns the
original object instead of acting twice. Every object also carries ``metadata[aedrova_key]``;
``find`` pages through a narrow list (one payment's refunds, one customer's invoices, the
newest coupons) and matches that metadata, because Stripe search is not available for coupons
or refunds and lags behind writes for invoices. A draft invoice also records the total and
item count it should reach, so an invoice left half-built by a crash never verifies as done.
Amounts are integers in the currency's smallest unit. All three actions move or promise
money, so all are consequential.

``revenue`` is a read: it totals balance transactions for a window ending now and for the
window of equal length before it, so a Finance Bud can report a real revenue change. It needs
only the ``balance_read`` permission, which also covers listing balance transactions.
"""

import re
import time
from urllib.parse import urlencode

from aedrova_site.bud_providers import validate_resource
from aedrova_site.bud_tools.http import checked_key, send
from aedrova_site.bud_tools.registry import Tool, register
from aedrova_site.store import Denied

API = "https://api.stripe.com/v1"
WRITE = frozenset({"aedrova:write"})
SCAN = 100
PAGES = 10
REVENUE_PAGES = 20  # per window, so at most 2000 balance transactions each
DAY = 86400
CHARGES = frozenset({"charge", "payment"})
REFUNDS = frozenset({"refund", "payment_refund"})
AMOUNT = {
    "type": "integer",
    "minimum": 1,
    "maximum": 10**10,
    "description": "Amount in the currency's smallest unit, such as cents",
}
CURRENCY = {"type": "string", "maxLength": 3, "description": "Three-letter ISO code, like usd"}
IDS = {
    "customer": re.compile(r"cus_[A-Za-z0-9]{1,100}"),
    "payment_intent": re.compile(r"pi_[A-Za-z0-9]{1,100}"),
    "object": re.compile(r"[A-Za-z0-9_]{1,120}"),
}


def _headers(token, key=None):
    headers = {"Authorization": "Bearer " + token}
    if key:
        headers["Idempotency-Key"] = key
    return headers


def _get(client, token, path):
    row = send(
        client,
        "Stripe",
        "GET",
        API + path,
        headers=_headers(token),
        missing="Stripe could not find that item in the connected account.",
    )
    if not isinstance(row, dict):
        raise Denied("Unsupported Stripe response.")
    return row


def _post(client, token, path, form, key):
    row = send(client, "Stripe", "POST", API + path, headers=_headers(token, key), form=form)
    if not isinstance(row, dict) or not IDS["object"].fullmatch(str(row.get("id", ""))):
        raise Denied("Unsupported Stripe response.")
    return row


def _account(resource):
    if validate_resource("stripe", resource) != resource:
        raise Denied("Choose a supported tool and resource.")


def _id(kind, value):
    if not isinstance(value, str) or not IDS[kind].fullmatch(value):
        raise Denied("Tool input " + kind + " is not a Stripe " + kind.replace("_", " ") + " id.")
    return value


def _currency(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-z]{3}", value.lower()):
        raise Denied("Tool input currency must be a three-letter code.")
    return value.lower()


def _marked(row, key):
    metadata = row.get("metadata") if isinstance(row, dict) else None
    return isinstance(metadata, dict) and metadata.get("aedrova_key") == key


def _find(client, token, resource, key, path, result, params=None):
    """Page through a list, newest first, for the object carrying this key."""
    _account(resource)
    checked_key(key)
    after = None
    for _ in range(PAGES):
        query = {**(params or {}), "limit": SCAN, **({"starting_after": after} if after else {})}
        page = _get(client, token, path + "?" + urlencode(query))
        rows = page.get("data") if isinstance(page.get("data"), list) else []
        for row in rows:
            if _marked(row, key) and IDS["object"].fullmatch(str(row.get("id", ""))):
                return result(row, key)
        if page.get("has_more") is not True or not rows:
            return None
        after = _id("object", rows[-1].get("id") if isinstance(rows[-1], dict) else None)
    return None


# ---------------------------------------------------------------- create_coupon


def _coupon_result(row, key):
    return {
        "id": str(row["id"]),
        "percent_off": row.get("percent_off"),
        "amount_off": row.get("amount_off"),
        "currency": row.get("currency"),
        "duration": row.get("duration"),
        "key": key,
    }


def create_coupon(client, token, resource, input, key):
    _account(resource)
    checked_key(key)
    percent, amount = input.get("percent_off"), input.get("amount_off")
    if (percent is None) == (amount is None):
        raise Denied("Give either percent_off or amount_off for the coupon.")
    form = {"duration": input["duration"]}
    if percent is not None:
        form["percent_off"] = format(percent, "g")
    else:
        if "currency" not in input:
            raise Denied("Give the currency for an amount_off coupon.")
        form.update(amount_off=str(amount), currency=_currency(input["currency"]))
    if input["duration"] == "repeating":
        if "duration_in_months" not in input:
            raise Denied("Give duration_in_months for a repeating coupon.")
        form["duration_in_months"] = str(input["duration_in_months"])
    if input.get("name"):
        form["name"] = input["name"]
    form["metadata[aedrova_key]"] = key
    return _coupon_result(_post(client, token, "/coupons", form, key), key)


def verify_coupon(client, token, resource, result):
    row = _get(client, token, "/coupons/" + _id("object", result["id"]))
    return (
        _marked(row, result["key"])
        and row.get("valid") is True
        and row.get("duration") == result["duration"]
        and row.get("percent_off") == result["percent_off"]
        and row.get("amount_off") == result["amount_off"]
    )


def find_coupon(client, token, resource, key, input=None):
    return _find(client, token, resource, key, "/coupons", _coupon_result)


# ---------------------------------------------------------------- create_invoice_draft


def _expected(row, field):
    """The total or item count recorded on the invoice when it was created."""
    value = (row.get("metadata") or {}).get("aedrova_" + field)
    if not isinstance(value, str) or not value.isdigit():
        raise Denied("Unsupported Stripe response.")
    return int(value)


def _invoice_result(row, key):
    return {
        "id": str(row["id"]),
        "customer": row.get("customer"),
        "currency": row.get("currency"),
        "total": _expected(row, "total"),
        "items": _expected(row, "items"),
        "status": row.get("status"),
        "url": "https://dashboard.stripe.com/invoices/" + str(row["id"]),
        "key": key,
    }


def create_invoice_draft(client, token, resource, input, key):
    _account(resource)
    checked_key(key)
    customer = _id("customer", input["customer"])
    currency = _currency(input["currency"])
    if not input["items"]:
        raise Denied("Add at least one invoice item.")
    total = sum(item["amount"] for item in input["items"])
    invoice = _post(
        client,
        token,
        "/invoices",
        {
            "customer": customer,
            "currency": currency,
            "auto_advance": "false",  # stays a draft; nothing is sent or charged
            "pending_invoice_items_behavior": "exclude",
            "metadata[aedrova_key]": key,
            "metadata[aedrova_total]": str(total),
            "metadata[aedrova_items]": str(len(input["items"])),
        },
        key,
    )
    for index, item in enumerate(input["items"]):
        _post(
            client,
            token,
            "/invoiceitems",
            {
                "customer": customer,
                "invoice": invoice["id"],
                "currency": currency,
                "amount": str(item["amount"]),
                "description": item["description"],
                "metadata[aedrova_key]": key,
            },
            key + ":item:" + str(index),
        )
    return {
        **_invoice_result(invoice, key),
        "customer": customer,
        "currency": currency,
        "total": total,
        "items": len(input["items"]),
        "status": "draft",
    }


def verify_invoice(client, token, resource, result):
    """Done only when every item landed: the subtotal and line count match the record."""
    path = "/invoices/" + _id("object", result["id"])
    row = _get(client, token, path)
    if not (
        _marked(row, result["key"])
        and row.get("status") == "draft"
        and row.get("customer") == result["customer"]
        and row.get("subtotal") == result["total"]
        and _expected(row, "total") == result["total"]
        and _expected(row, "items") == result["items"]
    ):
        return False
    lines = _get(client, token, path + "/lines?limit=" + str(SCAN))
    data = lines.get("data")
    return (
        lines.get("has_more") is False and isinstance(data, list) and len(data) == result["items"]
    )


def find_invoice(client, token, resource, key, input=None):
    customer = (input or {}).get("customer")
    params = {"customer": _id("customer", customer)} if customer else None
    return _find(client, token, resource, key, "/invoices", _invoice_result, params)


# ---------------------------------------------------------------- refund


def _refund_result(row, key):
    return {
        "id": str(row["id"]),
        "payment_intent": row.get("payment_intent"),
        "amount": row.get("amount"),
        "currency": row.get("currency"),
        "status": row.get("status"),
        "key": key,
    }


def refund(client, token, resource, input, key):
    _account(resource)
    checked_key(key)
    form = {"payment_intent": _id("payment_intent", input["payment_intent"])}
    if "amount" in input:
        form["amount"] = str(input["amount"])
    if input.get("reason"):
        form["reason"] = input["reason"]
    form["metadata[aedrova_key]"] = key
    return _refund_result(_post(client, token, "/refunds", form, key), key)


def verify_refund(client, token, resource, result):
    row = _get(client, token, "/refunds/" + _id("object", result["id"]))
    return (
        _marked(row, result["key"])
        and row.get("payment_intent") == result["payment_intent"]
        and row.get("amount") == result["amount"]
        and row.get("status") in {"pending", "requires_action", "succeeded"}
    )


def find_refund(client, token, resource, key, input=None):
    """Search only the refunds of the payment being refunded."""
    payment = (input or {}).get("payment_intent")
    if not payment:
        raise Denied("Finding an earlier refund needs its payment.")
    params = {"payment_intent": _id("payment_intent", payment)}
    return _find(client, token, resource, key, "/refunds", _refund_result, params)


# ---------------------------------------------------------------- revenue (read)


def _now():
    return int(time.time())


def _empty():
    return {
        "charges": {"count": 0, "amount": 0},
        "refunds": {"count": 0, "amount": 0},
        "fees": 0,
        "net": 0,
    }


def _whole(row, field):
    value = row.get(field)
    if not isinstance(value, int) or isinstance(value, bool):
        raise Denied("Unsupported Stripe response.")
    return value


def _window(client, token, start, end):
    """Per-currency totals for [start, end); also the skipped count and whether it is whole."""
    totals, skipped, after = {}, 0, None
    for _ in range(REVENUE_PAGES):
        query = {"created[gte]": start, "created[lt]": end, "limit": SCAN}
        if after:
            query["starting_after"] = after
        page = _get(client, token, "/balance_transactions?" + urlencode(query))
        rows = page.get("data") if isinstance(page.get("data"), list) else []
        for row in rows:
            if not isinstance(row, dict):
                raise Denied("Unsupported Stripe response.")
            kind = row.get("type")
            if kind not in CHARGES and kind not in REFUNDS:
                skipped += 1
                continue
            amount, fee, net = (_whole(row, f) for f in ("amount", "fee", "net"))
            entry = totals.setdefault(_currency(row.get("currency")), _empty())
            bucket = entry["charges" if kind in CHARGES else "refunds"]
            bucket["count"] += 1
            bucket["amount"] += abs(amount)
            entry["fees"] += fee
            entry["net"] += net
        if page.get("has_more") is not True:
            return totals, skipped, True
        if not rows:  # more promised but nothing to page from: do not claim a whole window
            return totals, skipped, False
        last = rows[-1]
        after = _id("object", last.get("id") if isinstance(last, dict) else None)
    return totals, skipped, False


def _change(current, previous):
    """Absolute change; a percent only against a positive base, where its sign is meaningful."""
    amount = current - previous
    return {
        "amount": amount,
        "percent": round(amount * 100 / previous, 1) if previous > 0 else None,
    }


def revenue(client, token, resource, input, key=None):
    _account(resource)
    days = input.get("days", 30)
    end = _now()
    start, before = end - days * DAY, end - 2 * days * DAY
    current, skipped, whole = _window(client, token, start, end)
    previous, skipped_before, whole_before = _window(client, token, before, start)
    currencies = {}
    for code in sorted(set(current) | set(previous)):
        now, then = current.get(code, _empty()), previous.get(code, _empty())
        currencies[code] = {
            "current": now,
            "previous": then,
            "change": {
                "charges": _change(now["charges"]["amount"], then["charges"]["amount"]),
                "net": _change(now["net"], then["net"]),
            },
        }
    result = {
        "days": days,
        "window": {"start": start, "end": end},
        "previous_window": {"start": before, "end": start},
        "currencies": currencies,
        "skipped": skipped + skipped_before,
        "complete": whole and whole_before,
        "coverage": "Charges and refunds from balance transactions, in the currency's smallest "
        "unit. Disputes, adjustments, payouts, transfers and other types are not included in "
        "net; they are counted in skipped.",
    }
    if not result["complete"]:
        result["note"] = (
            f"Only the first {REVENUE_PAGES * SCAN} balance transactions of each window were "
            "counted."
        )
    return result


register(
    Tool(
        name="stripe.revenue",
        provider="stripe",
        title="Revenue",
        description="Total Stripe charges, refunds, fees and net for the last N days and the "
        "N days before, per currency, with the change between them.",
        schema={
            "type": "object",
            "properties": {
                "days": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 90,
                    "description": "Length of the window in days, ending now (default 30)",
                }
            },
            "required": [],
        },
        effect="read",
        risk="low",
        scopes=frozenset(),
        run=revenue,
        verify=None,
        find=None,
    )
)


def _tool(name, title, description, properties, required, run, verify, find):
    return register(
        Tool(
            name="stripe." + name,
            provider="stripe",
            title=title,
            description=description,
            schema={"type": "object", "properties": properties, "required": required},
            effect="write",
            risk="consequential",
            scopes=WRITE,
            run=run,
            verify=verify,
            find=find,
        )
    )


_tool(
    "create_coupon",
    "Create coupon",
    "Create a Stripe coupon with either percent_off or amount_off plus currency.",
    {
        "percent_off": {"type": "number", "minimum": 0.01, "maximum": 100},
        "amount_off": AMOUNT,
        "currency": CURRENCY,
        "duration": {"type": "string", "enum": ["once", "repeating", "forever"]},
        "duration_in_months": {"type": "integer", "minimum": 1, "maximum": 36},
        "name": {"type": "string", "maxLength": 40},
    },
    ["duration"],
    create_coupon,
    verify_coupon,
    find_coupon,
)
_tool(
    "create_invoice_draft",
    "Draft invoice",
    "Create a draft Stripe invoice for an existing customer. It is not sent or charged.",
    {
        "customer": {"type": "string", "maxLength": 104, "description": "cus_ customer id"},
        "currency": CURRENCY,
        "items": {
            "type": "array",
            "maxItems": 20,
            "items": {
                "type": "object",
                "properties": {
                    "description": {"type": "string", "maxLength": 500},
                    "amount": AMOUNT,
                },
                "required": ["description", "amount"],
            },
        },
    },
    ["customer", "currency", "items"],
    create_invoice_draft,
    verify_invoice,
    find_invoice,
)
_tool(
    "refund",
    "Refund payment",
    "Refund a Stripe payment in full, or partly when amount is given.",
    {
        "payment_intent": {"type": "string", "maxLength": 103, "description": "pi_ payment id"},
        "amount": AMOUNT,
        "reason": {
            "type": "string",
            "enum": ["duplicate", "fraudulent", "requested_by_customer"],
        },
    },
    ["payment_intent"],
    refund,
    verify_refund,
    find_refund,
)
