"""Autonomous Bud scenarios A, C and F, end to end on the backend.

Each scenario runs through the worker's ``run_once``: a real task store, shared activity,
tool registry with the real Stripe, Notion and GitHub tool modules on one stateful
``httpx.MockTransport``, the agent loop, and the authority with injected SQL functions. The
model is scripted, but every turn decides from what the loop actually gave it (instructions
and tool results), the way a real model would.
"""

import json
import re
import time
from unittest.mock import MagicMock
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text
from test_bud_loop import Clock, Crash, Functions, call, finish

from aedrova_site import bud_worker
from aedrova_site.bud_connections import BudConnections
from aedrova_site.bud_tasks.activity import Activity
from aedrova_site.bud_tasks.authority import Authority
from aedrova_site.bud_tasks.loop import UNTRUSTED, Deps
from aedrova_site.bud_tasks.store import TaskStore
from aedrova_site.bud_tools import stripe as stripe_tools
from aedrova_site.config import Config
from aedrova_site.dots import DotService
from aedrova_site.store import Store

WORKER = "scenario-host:1:0000beef"
ACCOUNT = "acct_Aedrova123"
STRIPE_KEY = "rk_test_scenarioFixture000"
REPO = "acme/web"
ROOT_PAGE = "7f3c2a10-5b4e-4c1d-9a8f-2e6d1b0c9a11"
GH_TOKEN = "gh-scenario-fixture"
NOTION_TOKEN = "ntn-scenario-fixture"
NOW = 1_800_000_000  # the Stripe tool's clock in scenario A
DAY = 86400


def txn(tid, kind, amount, fee, days_ago):
    return {
        "id": tid,
        "object": "balance_transaction",
        "type": kind,
        "amount": amount,
        "fee": fee,
        "net": amount - fee,
        "currency": "usd",
        "created": NOW - int(days_ago * DAY),
        "status": "available",
    }


TXNS = [  # amounts in cents; days ago
    txn("txn_c1", "charge", 120_000, 3_510, 2),
    txn("txn_c2", "charge", 45_000, 1_335, 9),
    txn("txn_c3", "payment", 15_000, 465, 21),
    txn("txn_r1", "refund", -12_000, 0, 12),
    txn("txn_po", "payout", -100_000, 0, 5),  # not revenue
    txn("txn_edge", "charge", 20_000, 610, 30),  # exactly at the window boundary
    txn("txn_p1", "charge", 90_000, 2_640, 33),
    txn("txn_p2", "charge", 30_000, 900, 47),
    txn("txn_r0", "refund", -6_000, 0, 40),
    txn("txn_old", "charge", 999_999, 0, 75),  # outside both windows
]
ISSUE_URL = re.compile(r"https://github\.com/acme/web/issues/\d+")
LINK = re.compile(r"https://[^\s()]+")


# ---------------------------------------------------------------- fake providers


class Providers:
    """Stateful fake Stripe, Notion and GitHub APIs on one transport; keeps every request."""

    def __init__(self):
        self.seen = []
        self.issues = {}  # number -> GitHub issue row
        self.pages = {}  # id -> Notion page row
        self.children = {}  # page id -> Notion blocks as read back
        self.labels = {"pricing", "billing"}
        self.next_issue = 41
        self.edits = 0
        self.returned = []  # transaction ids in each balance_transactions response

    def __call__(self, request):
        self.seen.append(request)
        path = request.url.raw_path.decode()
        handler = {
            "api.stripe.com": self.stripe,
            "api.notion.com": self.notion,
            "api.github.com": self.github,
        }.get(request.url.host)
        if handler is None:
            raise AssertionError("Unexpected host " + request.url.host)
        answer = handler(request.method, path, request)
        return answer if isinstance(answer, httpx.Response) else httpx.Response(200, json=answer)

    def requests(self, host=None, method=None):
        return [
            (r.method, r.url.raw_path.decode())
            for r in self.seen
            if (host is None or r.url.host == host) and (method is None or r.method == method)
        ]

    # Stripe ------------------------------------------------------------

    def stripe(self, method, path, request):
        assert request.headers["Authorization"] == "Bearer " + STRIPE_KEY
        url = urlsplit(path)
        if (method, url.path) == ("GET", "/v1/balance_transactions"):
            query = {k: v[0] for k, v in parse_qs(url.query).items()}
            assert set(query) == {"created[gte]", "created[lt]", "limit"}
            low, high = int(query["created[gte]"]), int(query["created[lt]"])
            rows = sorted(
                (t for t in TXNS if low <= t["created"] < high),
                key=lambda t: t["created"],
                reverse=True,
            )
            self.returned.append([t["id"] for t in rows])
            return {"object": "list", "data": rows, "has_more": False, "url": url.path}
        raise AssertionError("Unexpected Stripe request " + method + " " + path)

    # GitHub ------------------------------------------------------------

    def github(self, method, path, request):
        assert request.headers["Authorization"] == "Bearer " + GH_TOKEN
        assert request.headers["X-GitHub-Api-Version"] == "2022-11-28"
        base = "/repos/" + REPO
        if method == "GET" and path.startswith(base + "/labels/"):
            name = path.rsplit("/", 1)[-1]
            if name in self.labels:
                return {"name": name, "color": "0e8a16"}
            return httpx.Response(404, json={"message": "Not Found"})
        if (method, path) == ("POST", base + "/issues"):
            sent = json.loads(request.content)
            number, self.next_issue = self.next_issue, self.next_issue + 1
            row = {
                "id": 9000 + number,
                "number": number,
                "html_url": f"https://github.com/{REPO}/issues/{number}",
                "title": sent["title"],
                "body": sent["body"],
                "state": "open",
                "labels": [{"name": n} for n in sent.get("labels", [])],
                "created_at": f"2026-12-05T10:{number:02d}:00Z",
            }
            self.issues[number] = row
            return httpx.Response(201, json=row)
        if method == "GET" and path == (
            base + "/issues?state=all&sort=created&direction=desc&per_page=50"
        ):
            return sorted(self.issues.values(), key=lambda r: r["number"], reverse=True)
        match = re.fullmatch(re.escape(base) + r"/issues/(\d+)", path)
        if method == "GET" and match:
            row = self.issues.get(int(match[1]))
            return row if row else httpx.Response(404, json={"message": "Not Found"})
        raise AssertionError("Unexpected GitHub request " + method + " " + path)

    # Notion ------------------------------------------------------------

    def notion(self, method, path, request):
        assert request.headers["Authorization"] == "Bearer " + NOTION_TOKEN
        assert request.headers["Notion-Version"] == "2026-03-11"
        if (method, path) == ("POST", "/v1/pages"):
            sent = json.loads(request.content)
            page_id = str(uuid4())
            title = "".join(t["text"]["content"] for t in sent["properties"]["title"]["title"])
            self.edits += 1
            row = {
                "object": "page",
                "id": page_id,
                "url": "https://www.notion.so/" + page_id.replace("-", ""),
                "in_trash": False,
                "archived": False,
                "parent": sent["parent"],
                "last_edited_time": f"2026-12-05T11:00:{self.edits:02d}.000Z",
                "properties": {
                    "title": {
                        "id": "title",
                        "type": "title",
                        "title": [{"type": "text", "plain_text": title}],
                    }
                },
            }
            self.pages[page_id] = row
            self.children[page_id] = [_read_back(block) for block in sent["children"]]
            return row
        if (method, path) == ("POST", "/v1/search"):
            rows = sorted(self.pages.values(), key=lambda p: p["last_edited_time"], reverse=True)
            return {"object": "list", "results": rows, "has_more": False, "next_cursor": None}
        match = re.fullmatch(r"/v1/pages/([0-9a-f-]{36})", path)
        if method == "GET" and match:
            row = self.pages.get(match[1])
            return row if row else httpx.Response(404, json={"object": "error"})
        match = re.fullmatch(r"/v1/blocks/([0-9a-f-]{36})/children\?page_size=100", path)
        if method == "GET" and match and match[1] in self.children:
            return {
                "object": "list",
                "results": self.children[match[1]],
                "has_more": False,
                "next_cursor": None,
            }
        raise AssertionError("Unexpected Notion request " + method + " " + path)


def _read_back(block):
    """A sent Notion block as the API returns it: rich text gains plain_text."""
    kind = block["type"]
    content = dict(block[kind])
    content["rich_text"] = [
        {**item, "plain_text": item["text"]["content"]} for item in content["rich_text"]
    ]
    return {"object": "block", "id": str(uuid4()), "type": kind, kind: content}


# ---------------------------------------------------------------- scripted model


class PolicyModel:
    """A scripted model whose every turn is decided from what the loop handed it.

    ``policy(seen)`` gets this turn's instructions and conversation and returns the response
    a real model would give for the scenario. Same interface as BudModel."""

    def __init__(self, policy):
        self.policy = policy
        self.calls, self.closed = [], 0

    def respond(self, task, instructions, input_items, functions, *, seq=None):
        seen = {
            "instructions": instructions,
            "input": json.loads(json.dumps(input_items)),
            "functions": [f["name"] for f in functions],
        }
        self.calls.append(seen)
        if len(self.calls) > 12:
            raise AssertionError("The scripted model is looping.")
        return self.policy(seen)

    def close(self, task):
        self.closed += 1


def outputs(seen):
    """call id -> the function result the loop gave the model."""
    return {
        i["call_id"]: i["output"] for i in seen["input"] if i.get("type") == "function_call_output"
    }


def called(seen):
    """call ids the model has already made, in order."""
    return [i["call_id"] for i in seen["input"] if i.get("type") == "function_call"]


def assessed(policy, topic):
    """Every Bud task starts by assessing its fit; then the scenario's policy decides."""

    def turn(seen):
        if "call_assess" not in called(seen):
            assert seen["functions"] == ["assess"]
            arguments = {"fit": "best_fit", "reason": "This is my kind of work.", "topic": topic}
            return call("assess", arguments, call_id="call_assess")
        return policy(seen)

    return turn


def result_json(output):
    """The tool result object inside a confirmed result, or None."""
    prefix = "Done and confirmed. Result:\n" + UNTRUSTED
    if not output.startswith(prefix):
        return None
    return json.loads(output[len(prefix) :])


def activity_block(instructions):
    if "<activity>" not in instructions:
        return ""
    return instructions[instructions.index("<activity>") : instructions.index("</activity>")]


def money(minor):
    return f"{minor / 100:,.2f}"


# ---------------------------------------------------------------- environment


@pytest.fixture
def env(tmp_path):
    config = Config(
        database=f"sqlite:///{tmp_path / 'scenarios.db'}",
        encryption_key=Fernet.generate_key().decode(),
        dots_enabled=True,
        notion_bud_writes=True,
        github_bud_writes=True,
    )
    store = Store(config.database, config.encryption_key)
    providers = Providers()
    transport = httpx.MockTransport(providers)
    dots = DotService(config, store, MagicMock(), transport=transport)
    connections = BudConnections(dots, transport=transport)
    dots.connections = connections
    clock = Clock()
    functions = Functions()
    workspace, user = str(uuid4()), str(uuid4())
    functions.roles[(workspace, user)] = "member"

    class Env:
        pass

    e = Env()
    e.store, e.providers, e.connections, e.functions = store, providers, connections, functions
    e.workspace, e.user, e.clock = workspace, user, clock
    e.tasks = TaskStore(store, clock=clock)
    e.activity = Activity(store, clock=clock)
    e.authority = Authority(store, functions=functions)

    def bud(name, role):
        dot = {
            "id": str(uuid4()),
            "workspace_id": workspace,
            "name": name,
            "role": role,
            "instructions": "",
            "version": 1,
        }
        functions.buds[dot["id"]] = dot
        return dot

    def connect(dot, provider, resource, secret, scopes=""):
        with store.tx() as db:
            db.execute(
                text(
                    "INSERT INTO bud_connections(id,dot,workspace,user_id,provider,resource,"
                    "dot_version,secret,expires,scopes) VALUES(:i,:d,:w,:u,:p,:r,:v,:s,:e,:sc)"
                ),
                {
                    "i": str(uuid4()),
                    "d": dot["id"],
                    "w": workspace,
                    "u": user,
                    "p": provider,
                    "r": resource,
                    "v": dot["version"],
                    "s": store.cipher.encrypt(secret.encode()).decode(),
                    "e": int(time.time()) + 3600,
                    "sc": scopes,
                },
            )

    def assign(dot, title, request, *, user=user):
        return e.tasks.create(
            workspace,
            dot["id"],
            user,
            request,
            title=title,
            billing_workspace=workspace,
            reply_to=str(uuid4()),
        )

    def deps(model):
        return Deps(
            tasks=e.tasks,
            activity=e.activity,
            model=model,
            authority=e.authority,
            connections=connections,
        )

    e.bud, e.connect, e.assign, e.deps = bud, connect, assign, deps
    yield e
    connections.close()
    dots.providers["github"].close()
    store.engine.dispose()


def rows(env, kind, user=None):
    return [r for r in env.activity.recent(env.workspace, user or env.user) if r["kind"] == kind]


# ---------------------------------------------------------------- Scenario A


def change_words(change):
    amount, percent = change["amount"], change["percent"]
    trend = "up" if amount >= 0 else "down"
    share = f" ({abs(percent)}%)" if percent is not None else " (no earlier figure)"
    return f"{trend} {money(abs(amount))}{share}"


def expected_revenue():
    """The scenario A totals computed straight from the fixture, independent of the tool."""

    def totals(low, high):
        rows = [t for t in TXNS if low <= t["created"] < high]
        charges = [t for t in rows if t["type"] in {"charge", "payment"}]
        refunds = [t for t in rows if t["type"] in {"refund", "payment_refund"}]
        return {
            "charges": sum(t["amount"] for t in charges),
            "charge_count": len(charges),
            "refund_count": len(refunds),
            "net": sum(t["net"] for t in charges + refunds),
        }

    now = totals(NOW - 30 * DAY, NOW)
    then = totals(NOW - 60 * DAY, NOW - 30 * DAY)
    return now, then


def test_scenario_a_finance_reads_stripe_reports_only_real_figures_and_is_findable(
    env, monkeypatch
):
    monkeypatch.setattr(stripe_tools, "_now", lambda: NOW)
    ledger = env.bud("Ledger", "Finance · Watch revenue and refunds")
    env.connect(ledger, "stripe", ACCOUNT, STRIPE_KEY)

    def finance(seen):
        done = outputs(seen)
        if "call_revenue" not in called(seen):
            assert "stripe__revenue" in seen["functions"]
            return call("stripe__revenue", {"days": 30}, call_id="call_revenue")
        revenue = result_json(done["call_revenue"])
        if revenue is None:
            return finish("I could not read Stripe, so I have no figures to report.")
        days = revenue["days"]
        lines = []
        for code, entry in revenue["currencies"].items():
            now, then, change = entry["current"], entry["previous"], entry["change"]
            lines.append(
                f"Revenue, last {days} days ({code.upper()}): charges "
                f"{money(now['charges']['amount'])} vs {money(then['charges']['amount'])} in "
                f"the {days} days before, {change_words(change['charges'])}. Net after refunds "
                f"and fees: {money(now['net'])} vs {money(then['net'])}, "
                f"{change_words(change['net'])}. {now['charges']['count']} charges and "
                f"{now['refunds']['count']} refunds this period."
            )
        if not revenue["complete"]:
            lines.append(revenue["note"])
        return finish("\n".join(lines))

    model = PolicyModel(assessed(finance, "stripe revenue review"))
    task = env.assign(
        ledger,
        "Stripe revenue review",
        "Review the last 30 days of Stripe and report the revenue change.",
    )

    assert bud_worker.run_once(env.deps(model), WORKER) is True

    done = env.tasks.get(task["id"])
    assert done["state"] == "completed" and done["lease_owner"] is None
    # Stripe was read through the registry: one list per window, nothing written anywhere.
    windows = [(NOW - 30 * DAY, NOW), (NOW - 60 * DAY, NOW - 30 * DAY)]
    assert env.providers.requests() == [
        (
            "GET",
            "/v1/balance_transactions?"
            + urlencode({"created[gte]": low, "created[lt]": high, "limit": 100}),
        )
        for low, high in windows
    ]
    assert all("Idempotency-Key" not in r.headers for r in env.providers.seen)
    # The transaction exactly at now-30 days counts once, in the current window (created[gte]).
    current_ids, previous_ids = env.providers.returned
    assert "txn_edge" in current_ids and "txn_edge" not in previous_ids
    [step] = env.tasks.steps(task["id"])
    assert step["tool"] == "stripe.revenue" and step["state"] == "done"
    # The posted reply quotes the computed change exactly, and no figure the tool did not return.
    now, then = expected_revenue()
    charges_pct = round((now["charges"] - then["charges"]) * 100 / then["charges"], 1)
    net_pct = round((now["net"] - then["net"]) * 100 / then["net"], 1)
    [reply] = env.functions.replies
    assert reply["reply_to"] == task["reply_to"]
    assert reply["body"] == done["result"]["report"]
    assert reply["body"] == (
        f"Revenue, last 30 days (USD): charges {money(now['charges'])} vs "
        f"{money(then['charges'])} in the 30 days before, up "
        f"{money(now['charges'] - then['charges'])} ({charges_pct}%). Net after refunds and "
        f"fees: {money(now['net'])} vs {money(then['net'])}, up "
        f"{money(now['net'] - then['net'])} ({net_pct}%). {now['charge_count']} charges and "
        f"{now['refund_count']} refunds this period."
    )
    assert (money(now["charges"]), charges_pct, net_pct) == ("2,000.00", 66.7, 64.8)
    figures = re.findall(r"\d[\d,]*(?:\.\d+)?", reply["body"])
    assert set(figures) == {
        "30",
        money(now["charges"]),
        money(then["charges"]),
        money(now["charges"] - then["charges"]),
        str(charges_pct),
        money(now["net"]),
        money(then["net"]),
        money(now["net"] - then["net"]),
        str(net_pct),
        str(now["charge_count"]),
        str(now["refund_count"]),
    }
    assert STRIPE_KEY not in json.dumps(model.calls)
    # A task_completed row records the report for the rest of the workspace.
    [completed] = rows(env, "task_completed")
    assert completed["summary"] == "Finished: Stripe revenue review"
    assert completed["details"]["report"] == reply["body"]
    assert completed["task"] == task["id"] and completed["actor"] == ledger["id"]

    # Another Bud of the same teammate finds that work with activity_search("revenue").
    compass = env.bud("Compass", "Product · Plan the roadmap")

    def product(seen):
        done = outputs(seen)
        if "call_search" not in called(seen):
            return call("activity_search", {"query": "revenue"}, call_id="call_search")
        found = done["call_search"]
        if "Finished: Stripe revenue review" in found:
            return finish("Ledger already reviewed Stripe revenue today; I'll use that review.")
        return finish("No earlier revenue review found; starting one.")

    other = PolicyModel(assessed(product, "quarter planning"))
    planning = env.assign(compass, "Quarter planning", "Plan next quarter's experiments.")
    assert bud_worker.run_once(env.deps(other), WORKER) is True

    found = outputs(other.calls[2])["call_search"]
    assert found.startswith(UNTRUSTED)
    assert "task_completed: Finished: Stripe revenue review" in found
    assert env.tasks.get(planning["id"])["result"] == {
        "report": "Ledger already reviewed Stripe revenue today; I'll use that review."
    }
    # Another person in the workspace cannot see this teammate's Bud work.
    assert env.activity.search(env.workspace, str(uuid4()), "revenue") == []


# ---------------------------------------------------------------- Scenario C


def test_scenario_c_pricing_task_builds_on_completed_work_instead_of_redoing_it(env):
    env.activity.record(
        env.workspace,
        "main",
        "agent",
        "build_completed",
        "pricing page with annual plan",
        refs=["https://github.com/acme/web/pull/88"],
    )
    ledger = env.bud("Ledger", "Finance · Watch revenue and refunds")
    env.connect(ledger, "github", REPO, GH_TOKEN, "aedrova:write")

    def finance(seen):
        done = outputs(seen)
        context = activity_block(seen["instructions"])
        if "pricing page with annual plan" in context:
            pr = re.search(r"https://github\.com/acme/web/pull/\d+", context)[0]
            return finish(
                "The pricing page with an annual plan is already built (" + pr + "). "
                "I didn't start new work; the annual discount can be checked there."
            )
        # Without that context, a real model would start the work itself.
        if "call_new_work" not in called(seen):
            return call(
                "github__create_issue",
                {"title": "Add an annual plan to pricing", "body": "Yearly discount."},
                call_id="call_new_work",
            )
        return finish("Opened an issue to add an annual plan: " + done["call_new_work"][:80])

    model = PolicyModel(assessed(finance, "annual pricing"))
    task = env.assign(
        ledger,
        "Annual pricing",
        "Add an annual plan option to our pricing so yearly customers get a discount.",
    )

    assert bud_worker.run_once(env.deps(model), WORKER) is True

    # The loop put the earlier build into the instructions, framed as data.
    context = activity_block(model.calls[0]["instructions"])
    assert "pricing page with annual plan" in context
    assert "https://github.com/acme/web/pull/88" in context
    # The report references it, and no new work was started anywhere.
    done = env.tasks.get(task["id"])
    assert done["state"] == "completed"
    [reply] = env.functions.replies
    assert reply["body"].startswith("The pricing page with an annual plan is already built")
    assert "https://github.com/acme/web/pull/88" in reply["body"]
    assert env.providers.seen == []
    assert env.tasks.steps(task["id"]) == []
    assert rows(env, "action") == []
    assert len(model.calls) == 2


# ---------------------------------------------------------------- Scenario F

ISSUES = (
    ("call_issue_checkout", "Annual plan checkout", "Add the yearly option to checkout."),
    ("call_issue_emails", "Annual plan renewal emails", "Remind yearly customers before renewal."),
)


def product_policy(seen):
    """Two GitHub issues, then a Notion page linking both, then a report with the 3 links."""
    done = outputs(seen)
    made = called(seen)
    links = {}
    for call_id, title, body in ISSUES:
        tries = [c for c in made if c.startswith(call_id)]
        if not tries:
            return call(
                "github__create_issue",
                {"title": title, "body": body, "labels": ["pricing"]},
                call_id=call_id,
            )
        last = tries[-1]
        if last not in done:
            raise AssertionError("The loop asked the model before answering " + last)
        if "did not complete" in done[last]:  # a real model retries work that never landed
            return call(
                "github__create_issue",
                {"title": title, "body": body, "labels": ["pricing"]},
                call_id=f"{call_id}_{len(tries) + 1}",
            )
        if not done[last].startswith("Done and confirmed"):
            return finish(f"{title} could not be confirmed, so I stopped there.")
        links[title] = ISSUE_URL.findall(done[last])[0]
    if "call_page" not in made:
        markdown = "# Annual plan launch\n" + "\n".join(
            f"- {title}: {url}" for title, url in links.items()
        )
        return call(
            "notion__create_page",
            {"parent_id": ROOT_PAGE, "title": "Annual plan launch", "markdown": markdown},
            call_id="call_page",
        )
    page = result_json(done["call_page"])
    if page is None:
        return finish("The issues are open, but the Notion page could not be confirmed.")
    return finish(
        "Annual plan launch is planned.\n"
        f"- Notion plan: {page['url']}\n"
        + "\n".join(f"- {title}: {url}" for title, url in links.items())
    )


def test_scenario_f_three_step_product_task_survives_a_crash_without_duplicates(env, monkeypatch):
    compass = env.bud("Compass", "Product · Plan the roadmap")
    env.connect(compass, "github", REPO, GH_TOKEN, "aedrova:write")
    env.connect(compass, "notion", ROOT_PAGE, NOTION_TOKEN, "aedrova:write")
    model = PolicyModel(assessed(product_policy, "annual plan launch"))
    task = env.assign(
        compass,
        "Annual plan launch",
        "Plan the annual plan launch: open GitHub issues for checkout and renewal emails, "
        "and a Notion page that links them.",
    )

    real_finish = env.tasks.finish_step
    finished = []

    def crash_on_second_write(step_id, *args, **kwargs):
        finished.append(step_id)
        if len(finished) == 2:
            raise Crash()  # the worker dies after the 2nd write landed, before its step ends
        return real_finish(step_id, *args, **kwargs)

    monkeypatch.setattr(env.tasks, "finish_step", crash_on_second_write)
    with pytest.raises(Crash):
        bud_worker.run_once(env.deps(model), WORKER)

    crashed = env.tasks.get(task["id"])
    assert crashed["state"] == "running" and crashed["lease_owner"] is None
    open_step = env.tasks.open_step(task["id"])
    assert open_step["tool"] == "github.create_issue" and open_step["state"] == "started"
    assert len(env.providers.issues) == 2  # the second issue exists; only its step is open
    issue = ("GET", f"/repos/{REPO}/labels/pricing"), ("POST", f"/repos/{REPO}/issues")
    assert env.providers.requests() == [
        *issue,
        ("GET", f"/repos/{REPO}/issues/41"),
        *issue,
        ("GET", f"/repos/{REPO}/issues/42"),
    ]
    env.providers.seen.clear()

    assert bud_worker.run_once(env.deps(model), WORKER) is True

    done = env.tasks.get(task["id"])
    assert done["state"] == "completed"
    # No duplicates: resume posted no issue, and exactly one page was created.
    resumed = env.providers.requests(host="api.github.com")
    assert ("POST", f"/repos/{REPO}/issues") not in resumed
    assert sorted(env.providers.issues) == [41, 42]
    assert len(env.providers.pages) == 1
    # Resume found the second issue by its marker, then verified it by reading it back.
    assert resumed == [
        ("GET", f"/repos/{REPO}/issues?state=all&sort=created&direction=desc&per_page=50"),
        ("GET", f"/repos/{REPO}/issues/42"),
    ]
    assert env.providers.requests(host="api.notion.com", method="POST") == [("POST", "/v1/pages")]

    # Each write carries its step's idempotency marker.
    [page_id] = env.providers.pages
    page_url = env.providers.pages[page_id]["url"]
    issue_urls = [env.providers.issues[n]["html_url"] for n in (41, 42)]
    for seq, number in ((1, 41), (2, 42)):
        body = env.providers.issues[number]["body"]
        assert body.endswith(f"\n\n<!-- aedrova:{task['id']}:{seq} -->")
    blocks = env.providers.children[page_id]
    texts = [b[b["type"]]["rich_text"][0]["plain_text"] for b in blocks]
    assert texts[-1] == f"aedrova:{task['id']}:3"
    # The page links both issues.
    assert all(any(url in t for t in texts) for url in issue_urls)

    # Every step is done and was verified by reading it back.
    steps = env.tasks.steps(task["id"])
    assert [(s["tool"], s["state"]) for s in steps] == [
        ("github.create_issue", "done"),
        ("github.create_issue", "done"),
        ("notion.create_page", "done"),
    ]
    assert [s["external_ref"] for s in steps] == [*issue_urls, page_url]
    assert [s["idempotency_key"] for s in steps] == [f"{task['id']}:{n}" for n in (1, 2, 3)]
    assert ("GET", f"/v1/pages/{page_id}") in env.providers.requests(host="api.notion.com")
    assert ("GET", f"/v1/blocks/{page_id}/children?page_size=100") in env.providers.requests(
        host="api.notion.com"
    )
    assert sorted(r for a in rows(env, "action") for r in a["refs"]) == sorted(
        [*issue_urls, page_url]
    )

    # The final summary lists exactly the three links.
    [reply] = env.functions.replies
    assert sorted(LINK.findall(reply["body"])) == sorted([page_url, *issue_urls])
    assert reply["body"] == done["result"]["report"]
    # The model was not asked again about the interrupted call: it got the found result.
    after = outputs(model.calls[3])
    assert after["call_issue_emails"].startswith("Done and confirmed: Create issue: ")
    assert issue_urls[1] in after["call_issue_emails"]
    assert len(model.calls) == 5
