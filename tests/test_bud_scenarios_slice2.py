"""Autonomous Bud scenarios B and D, and a duplicate topic, end to end on the backend.

Tasks are assigned and approvals decided through the HTTP API, then advanced by the worker's
``run_once``: the real task store, shared activity, tool registry with the real Notion read and
Buffer draft tools on one stateful ``httpx.MockTransport``, the agent loop, and the authority
with injected SQL functions. One scripted model plays every Bud; each turn decides from what
the loop actually gave that Bud (its instructions and tool results), the way a real model would.
"""

import json
import re
import time
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import text
from test_bud_loop import Functions, call, finish

from aedrova_site import bud_worker
from aedrova_site.app import create_app
from aedrova_site.bud_connections import BudConnections
from aedrova_site.bud_tasks import profiles
from aedrova_site.bud_tasks.authority import Authority
from aedrova_site.bud_tasks.loop import CONTINUE_ALONE, UNTRUSTED, Deps
from aedrova_site.config import Config
from aedrova_site.dots import DotService
from aedrova_site.store import Denied

WORKER = "scenario-host:2:0000cafe"
OTHER_WORKER = "scenario-host:3:0000f00d"
NOTION_TOKEN = "ntn-slice2-fixture"
BUFFER_TOKEN = "buf-slice2-fixture"
BUFFER_ORG = "org_launch"
CHANNEL = "ch_launch"
COMPETITOR_PAGE = "3b9d2f4e-1a7c-4e5b-8d6f-0c2a9e7b5d31"
PRICING_PAGE = "8e1f6a2b-4c3d-4b7a-9e5f-1d0c3b2a6f48"
PAGES = {
    COMPETITOR_PAGE: (
        "Competitor notes",
        [
            "Rival A: $29/month, launched an AI writer in May",
            "Rival B: $35/month, ended its free tier",
            "Rival C: $19/month, no team plan",
        ],
    ),
    PRICING_PAGE: ("Our pricing", ["Starter $24/month", "Team $49/month"]),
}


# ---------------------------------------------------------------- fake providers


class Providers:
    """Stateful fake Notion and Buffer APIs on one transport; keeps every request."""

    def __init__(self):
        self.seen = []
        self.posts = {}  # Buffer post id -> row
        self.created = []  # createPost inputs, in order
        self.buffer_revoked = False  # the Buffer token was revoked: every call answers 401

    def __call__(self, request):
        self.seen.append(request)
        if request.url.host == "api.notion.com":
            return self.notion(request)
        if request.url.host == "api.buffer.com":
            return self.buffer(request)
        raise AssertionError("Unexpected host " + request.url.host)

    def requests(self, host=None):
        return [
            (r.method, r.url.host, r.url.raw_path.decode())
            for r in self.seen
            if host is None or r.url.host == host
        ]

    def notion(self, request):
        assert request.headers["Authorization"] == "Bearer " + NOTION_TOKEN
        assert request.method == "GET"
        path = request.url.raw_path.decode()
        match = re.fullmatch(r"/v1/pages/([0-9a-f-]{36})", path)
        if match and match[1] in PAGES:
            title, _ = PAGES[match[1]]
            return httpx.Response(
                200,
                json={
                    "object": "page",
                    "id": match[1],
                    "properties": {"title": {"type": "title", "title": [{"plain_text": title}]}},
                },
            )
        match = re.fullmatch(r"/v1/blocks/([0-9a-f-]{36})/children\?page_size=100", path)
        if match and match[1] in PAGES:
            _, lines = PAGES[match[1]]
            blocks = [
                {
                    "object": "block",
                    "type": "bulleted_list_item",
                    "bulleted_list_item": {"rich_text": [{"plain_text": line}]},
                }
                for line in lines
            ]
            return httpx.Response(200, json={"object": "list", "results": blocks})
        raise AssertionError("Unexpected Notion request " + path)

    def buffer(self, request):
        assert request.headers["Authorization"] == "Bearer " + BUFFER_TOKEN
        if self.buffer_revoked:
            return httpx.Response(401, json={})
        payload = json.loads(request.content)
        query, variables = payload["query"], payload["variables"]
        if "createPost" in query:
            sent = variables["input"]
            self.created.append(sent)
            post_id = f"post_launch_{len(self.created)}"
            row = {"id": post_id, "channelId": sent["channelId"], "status": "draft"}
            self.posts[post_id] = row
            return httpx.Response(200, json={"data": {"createPost": {"post": row}}})
        if "channels(" in query:
            assert variables == {"input": {"organizationId": BUFFER_ORG}}
            channel = {
                "id": CHANNEL,
                "name": "Launch LinkedIn",
                "service": "linkedin",
                "organizationId": BUFFER_ORG,
                "allowedActions": ["scheduleUpdates"],
                "isDisconnected": False,
                "isLocked": False,
                "isQueuePaused": False,
            }
            return httpx.Response(200, json={"data": {"channels": [channel]}})
        if "post(input" in query:
            row = self.posts[variables["input"]["id"]]
            return httpx.Response(200, json={"data": {"post": row}})
        raise AssertionError("Unexpected Buffer query " + query)


# ---------------------------------------------------------------- scripted model


class TeamModel:
    """One scripted model for every Bud: ``policies[dot](seen)`` decides that Bud's turn from
    what the loop handed it. Same interface as BudModel."""

    def __init__(self, policies):
        self.policies = policies
        self.calls, self.closed = [], 0

    def respond(self, task, instructions, input_items, functions, *, seq=None):
        seen = {
            "task": task["id"],
            "dot": task["dot"],
            "instructions": instructions,
            "input": json.loads(json.dumps(input_items)),
            "functions": [f["name"] for f in functions],
        }
        self.calls.append(seen)
        if len(self.calls) > 30:
            raise AssertionError("The scripted model is looping.")
        return self.policies[task["dot"]](seen)

    def close(self, task):
        self.closed += 1

    def turns(self, task_id):
        return [seen for seen in self.calls if seen["task"] == task_id]


def outputs(seen):
    """call id -> the function result the loop gave the model."""
    return {
        i["call_id"]: i["output"] for i in seen["input"] if i.get("type") == "function_call_output"
    }


def called(seen):
    return [i["call_id"] for i in seen["input"] if i.get("type") == "function_call"]


def team_section(instructions):
    if "<team>" not in instructions or "</team>" not in instructions:
        return ""
    return instructions[instructions.index("<team>") : instructions.index("</team>")]


def result_json(output):
    """The tool result object inside a confirmed result, or None."""
    prefix = "Done and confirmed. Result:\n" + UNTRUSTED
    if not output.startswith(prefix):
        return None
    return json.loads(output[len(prefix) :])


def assess(fit, reason, topic, **extra):
    return call("assess", {"fit": fit, "reason": reason, "topic": topic, **extra}, "call_assess")


def notes_report(output):
    """A report quoting only what the Notion read returned."""
    page = result_json(output)
    if page is None:
        return None
    records = page["records"]
    return f"{records['title'][0]} (Notion): " + "; ".join(
        line.removeprefix("- ") for line in records["text"].splitlines()
    )


def team_results(output):
    """[(name, state, body)] from the parts' results the loop handed the parent."""
    block = output[output.index("<results>") + len("<results>") : output.index("</results>")]
    parts = []
    for line in block.strip().splitlines():
        header = re.fullmatch(r"- (.+?) \((\w+)\), part: .*", line)
        if header:
            parts.append([header[1], header[2], []])
        else:
            parts[-1][2].append(line)
    return [(name, state, "\n".join(body)) for name, state, body in parts]


# ---------------------------------------------------------------- environment


@pytest.fixture
def env(tmp_path):
    config = Config(
        database=f"sqlite:///{tmp_path / 'slice2.db'}",
        encryption_key=Fernet.generate_key().decode(),
        dots_enabled=True,
        buffer_bud_writes=True,
    )
    app = create_app(config)
    config = app.state.config
    config.bud_tasks_enabled = True  # as the API tests do: no codex rates are needed here
    store = app.state.store
    providers = Providers()
    transport = httpx.MockTransport(providers)
    dots = DotService(config, store, MagicMock(), transport=transport)
    connections = BudConnections(dots, transport=transport)
    dots.connections = connections
    functions = Functions()
    workspace, user, other = str(uuid4()), str(uuid4()), str(uuid4())
    functions.roles[(workspace, user)] = "member"
    functions.roles[(workspace, other)] = "member"
    service = app.state.bud_tasks
    service.authority = Authority(store, functions=functions)

    def require(token, ws, **_kwargs):
        if (ws, token) not in functions.roles:
            raise Denied("You no longer have access to this workspace.")
        return {"id": token}

    def billing_context(token, ws):
        require(token, ws)
        return {"workspace": ws, "billing_workspace": ws, "user_id": token}

    identity = app.state.identity
    identity.user = lambda token: {"id": token}
    identity.require, identity.billing_context = require, billing_context

    class Env:
        pass

    e = Env()
    e.store, e.providers, e.functions = store, providers, functions
    e.workspace, e.user, e.other = workspace, user, other
    e.tasks, e.activity, e.authority = service.tasks, service.activity, service.authority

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
        return dot["id"]

    def connect(dot, provider, resource, secret, *, scopes="", owner=None):
        with store.tx() as db:
            db.execute(
                text(
                    "INSERT INTO workspace_connections(id,workspace,provider,resource,"
                    "connected_by,kind,secret,expires,scopes) "
                    "VALUES(:i,:w,:p,:r,:u,'token',:s,:e,:sc) "
                    "ON CONFLICT(workspace,provider,resource) DO NOTHING"
                ),
                {
                    "i": str(uuid4()),
                    "w": workspace,
                    "u": owner or user,
                    "p": provider,
                    "r": resource,
                    "s": store.cipher.encrypt(secret.encode()).decode(),
                    "e": int(time.time()) + 3600,
                    "sc": scopes,
                },
            )

    def connect_buffer(dot):
        envelope = {"access": BUFFER_TOKEN, "token_expires": int(time.time()) + 3600}
        connect(dot, "buffer", BUFFER_ORG, json.dumps(envelope), scopes="posts:write")

    def api(method, path, who=None, **kwargs):
        headers = {"authorization": "Bearer " + (who or user)}
        response = e.client.request(method, path, headers=headers, **kwargs)
        assert response.status_code == 200, response.text
        return response.json()

    def assign(dot, title, request, who=None):
        body = {
            "workspace": workspace,
            "dot": dot,
            "request": request,
            "title": title,
            "question": str(uuid4()),
        }
        return api("POST", "/api/buds/tasks", who, json=body)["task"]

    def deps(model):
        return Deps(
            tasks=e.tasks,
            activity=e.activity,
            model=model,
            authority=e.authority,
            connections=connections,
        )

    def drain(model, worker=WORKER):
        """run_once until there is nothing left to do; returns how many tasks ran."""
        ran = 0
        while bud_worker.run_once(deps(model), worker):
            ran += 1
            assert ran <= 10, "the worker never ran out of work"
        return ran

    e.bud, e.connect, e.connect_buffer, e.api, e.assign = bud, connect, connect_buffer, api, assign
    e.deps, e.drain = deps, drain
    with TestClient(app) as client:
        e.client = client
        yield e
    connections.close()
    dots.providers["github"].close()
    store.engine.dispose()


def rows(env, kind, user=None):
    return [r for r in env.activity.recent(env.workspace, user or env.user) if r["kind"] == kind]


def approvals(env, task_id):
    with env.store.tx(write=False) as db:
        return [
            dict(row)
            for row in db.execute(
                text("SELECT * FROM bud_approvals WHERE task=:t"), {"t": task_id}
            ).mappings()
        ]


# ---------------------------------------------------------------- Scenario B

WEB_APP = "build a complete web app for our launch"
B_REASON = "A complete web app is code work, and I plan campaigns and write posts."
B_REQUEST = "Build a complete web app for our launch, with sign-up and a pricing page."
B_CONTEXT = "Marketing can write the launch copy for the app once it exists."


def test_scenario_b_marketing_hands_a_web_app_to_aedrova_without_running_tools(env):
    spark = env.bud("Spark", "Marketing · Plan launches and posts")
    scout = env.bud("Scout", "Research · Watch competitors")
    env.connect_buffer(spark)  # app tools are on offer, so "no app calls" means something
    marketing = profiles.ROLES["marketing"]
    problems = []

    def marketing_policy(seen):
        if "call_assess" in called(seen):
            problems.append("asked again after the hand-off")
            return finish("I tried anyway.")
        team = team_section(seen["instructions"])
        knows = (
            "- main: " + profiles.MAIN_AGENT in team
            and "- build an app or website: Aedrova (main)" in team
            and all("- " + item in team for item in marketing["strengths"])
            and "Marketing" in seen["instructions"]
        )
        if not knows:
            # Without the roster and its own profile a model has no one to hand this to.
            problems.append("the instructions lacked the Aedrova roster line or the profile")
            return assess("best_fit", "Launch work is mine.", "launch web app")
        return assess(
            "not_suitable",
            B_REASON,
            "launch web app",
            better="main",
            handoff_request=B_REQUEST,
            handoff_context=B_CONTEXT,
        )

    model = TeamModel({spark: marketing_policy})
    task = env.assign(spark, "Launch web app", WEB_APP)

    assert env.drain(model) == 1

    assert problems == []
    [turn] = model.turns(task["id"])
    assert turn["functions"] == ["assess"]
    assert scout in team_section(turn["instructions"])  # the whole roster was offered
    # No app tool ran: nothing reached a provider and the task has no steps.
    assert env.providers.seen == []
    assert env.tasks.steps(task["id"]) == []
    done = env.tasks.get(task["id"])
    assert done["state"] == "completed" and done["fit"] == "not_suitable"
    handoff = {"target": "main", "request": B_REQUEST, "context": B_CONTEXT}
    assert done["handoff"] == handoff
    # The reply gives the reason, names Aedrova and says what Marketing is best used for.
    [reply] = env.functions.replies
    assert reply["reply_to"] == task["reply_to"]
    assert reply["body"] == (
        B_REASON
        + "\n\nAedrova is a better fit for this, so I suggested handing it over.\n"
        + "I'm best used for: "
        + ", ".join(marketing["best_for"])
        + "."
    )
    assert reply["body"] == done["result"]["report"]
    [offered] = rows(env, "handoff_offered")
    assert offered["task"] == task["id"] and offered["actor"] == spark
    assert offered["summary"] == "Suggested Aedrova for: Launch web app"
    assert offered["details"] == {"target": "main", "reason": B_REASON}
    assert len(rows(env, "task_completed")) == 1
    # The app reads the same hand-off back, parsed, through the API.
    detail = env.api("GET", f"/api/buds/tasks/{task['id']}")
    assert detail["task"]["handoff"] == handoff
    assert detail["task"]["fit"] == "not_suitable"
    assert "handoff_note" not in detail["task"] and detail["children"] == []


# ---------------------------------------------------------------- Scenario D

LAUNCH = "plan our launch: competitor research and a campaign"
RESEARCH_PART = "Research our three main competitors from the shared competitor notes"
CAMPAIGN_PART = "Draft the launch campaign post in Buffer"
PLAN = "Scout researches competitors, Spark drafts the campaign post, I combine them."
PREVIEW = f"I'll ask Scout to {RESEARCH_PART}; Spark to {CAMPAIGN_PART}. Approve to start them."
POST_TEXT = "We launch on Monday: plans from $24/month, with a team plan from day one."
ALONE = "I planned the launch on my own: research first, then the campaign post."
RESEARCH_REPORT = (
    "Competitor notes (Notion): Rival A: $29/month, launched an AI writer in May; "
    "Rival B: $35/month, ended its free tier; Rival C: $19/month, no team plan"
)
CAMPAIGN_REPORT = f'Drafted the launch post in Buffer as post_launch_1 on {CHANNEL}: "{POST_TEXT}"'
CONSOLIDATED = "Launch plan from the team's parts:"


def launch_team(env):
    compass = env.bud("Compass", "Product · Plan the roadmap")
    scout = env.bud("Scout", "Research · Watch competitors")
    spark = env.bud("Spark", "Marketing · Plan launches and posts")
    env.connect(scout, "notion", COMPETITOR_PAGE, NOTION_TOKEN)
    env.connect_buffer(spark)
    problems = []

    def product(seen):
        done, made = outputs(seen), called(seen)
        if "call_assess" not in made:
            team = team_section(seen["instructions"])
            listed = [f"- {scout}: Scout (Research)", f"- {spark}: Spark (Marketing)"]
            if not all(line in team for line in listed):
                problems.append("the roster did not list Research and Marketing")
            return assess("collaborative", "Research and marketing both matter.", "launch plan")
        if "call_delegate" not in made:
            if "delegate" not in seen["functions"]:
                problems.append("delegate was not offered")
                return finish("I could not ask the team.")
            parts = [
                {"bud": scout, "request": RESEARCH_PART},
                {"bud": spark, "request": CAMPAIGN_PART},
            ]
            return call("delegate", {"parts": parts, "plan": PLAN}, "call_delegate")
        answer = done["call_delegate"]
        if answer == CONTINUE_ALONE:
            return finish(ALONE)
        # Cite every completed part exactly; the loop names the parts that did not complete.
        lines = [CONSOLIDATED]
        lines += [
            f"- {name}: {body}"
            for name, state, body in team_results(answer)
            if state == "completed"
        ]
        return finish("\n".join(lines))

    def research(seen):
        done, made = outputs(seen), called(seen)
        if "call_assess" not in made:
            return assess("best_fit", "Competitor research is mine.", "competitor research")
        if "call_read" not in made:
            return call("notion__read_page", {}, "call_read")
        return finish(notes_report(done["call_read"]) or "I could not read the notes.")

    def campaign(seen):
        done, made = outputs(seen), called(seen)
        if "call_assess" not in made:
            return assess("best_fit", "Campaign copy is mine.", "launch campaign")
        if "call_draft" not in made:
            return call(
                "buffer__create_draft", {"channel": CHANNEL, "text": POST_TEXT}, "call_draft"
            )
        draft = result_json(done["call_draft"])
        if draft is None:
            return finish("The Buffer draft could not be confirmed.")
        return finish(
            f"Drafted the launch post in Buffer as {draft['id']} on {draft['channel']}: "
            f'"{POST_TEXT}"'
        )

    model = TeamModel({compass: product, scout: research, spark: campaign})
    return compass, scout, spark, model, problems


def start_launch(env):
    compass, scout, spark, model, problems = launch_team(env)
    parent = env.assign(compass, "Launch plan", LAUNCH)
    assert env.drain(model) == 1  # the parent proposes the parts and waits for approval
    assert env.tasks.get(parent["id"])["state"] == "awaiting_approval"
    assert env.drain(model) == 0  # nothing runs until someone decides
    return parent, scout, spark, model, problems


def decide(env, parent, approve):
    """The assigner decides through the API, as the app does."""
    detail = env.api("GET", f"/api/buds/tasks/{parent['id']}")
    approval = detail["approval"]
    assert approval["preview"] == PREVIEW and approval["state"] == "pending"
    env.api("POST", f"/api/buds/approvals/{approval['id']}", json={"approve": approve})
    return approval


def test_scenario_d_product_splits_a_launch_across_research_and_marketing(env):
    parent, scout, spark, model, problems = start_launch(env)
    assert env.tasks.children(parent["id"]) == []
    assert env.functions.replies == []

    decide(env, parent, approve=True)
    # The parent starts the parts and waits, each part runs, the worker wakes the parent once
    # both have ended, and the parent consolidates.
    assert env.drain(model) == 4

    assert problems == []
    # Parts post nothing in chat: the parent's single reply is the only one.
    assert [r["reply_to"] for r in env.functions.replies] == [parent["reply_to"]]
    [approval] = approvals(env, parent["id"])
    assert approval["state"] == "approved" and approval["decided_by"] == env.user
    children = {child["dot"]: child for child in env.tasks.children(parent["id"])}
    assert set(children) == {scout, spark}
    for child in children.values():
        assert child["origin"] == "delegation" and child["parent_id"] == parent["id"]
        assert child["reply_to"] is None and child["state"] == "completed"
        assert child["assigned_by"] == env.user
    research, campaign = children[scout], children[spark]
    assert research["title"] == RESEARCH_PART and campaign["title"] == CAMPAIGN_PART
    assert research["result"] == {"report": RESEARCH_REPORT}
    assert campaign["result"] == {"report": CAMPAIGN_REPORT}
    # Each part used its own tools: Research read Notion, Marketing drafted in Buffer.
    assert [(s["tool"], s["state"]) for s in env.tasks.steps(research["id"])] == [
        ("notion.read_page", "done")
    ]
    [draft_step] = env.tasks.steps(campaign["id"])
    assert (draft_step["tool"], draft_step["state"]) == ("buffer.create_draft", "done")
    assert draft_step["external_ref"] == "post_launch_1"
    [sent] = env.providers.created
    assert sent["channelId"] == CHANNEL and sent["text"] == POST_TEXT
    assert sent["saveToDraft"] is True
    assert env.tasks.steps(parent["id"]) == []
    # The parent's single reply cites both parts exactly.
    [reply] = env.functions.replies
    assert reply["reply_to"] == parent["reply_to"]
    first, *cited = reply["body"].split("\n")
    assert first == CONSOLIDATED  # parts come back in creation order (same instant: by id)
    assert sorted(cited) == ["- Scout: " + RESEARCH_REPORT, "- Spark: " + CAMPAIGN_REPORT]
    done = env.tasks.get(parent["id"])
    assert done["state"] == "completed" and done["fit"] == "collaborative"
    assert done["result"] == {"report": reply["body"]}
    assert len(model.turns(parent["id"])) == 3  # assess, delegate, consolidate
    # Activity: one delegation, two finished parts, one completed task (the parent's).
    [delegated] = rows(env, "delegated")
    assert delegated["task"] == parent["id"]
    assert delegated["summary"] == "Asked Scout, Spark to help with: Launch plan"
    assert sorted(r["task"] for r in rows(env, "part_done")) == sorted(
        [research["id"], campaign["id"]]
    )
    assert [r["task"] for r in rows(env, "task_completed")] == [parent["id"]]
    # The app shows the parts under the parent.
    detail = env.api("GET", f"/api/buds/tasks/{parent['id']}")
    assert sorted((c["name"], c["state"]) for c in detail["children"]) == [
        ("Scout", "completed"),
        ("Spark", "completed"),
    ]
    assert detail["approval"] is None


def test_scenario_d_a_blocked_part_still_wakes_the_parent_and_is_named(env):
    parent, scout, spark, model, problems = start_launch(env)
    env.providers.buffer_revoked = True  # Marketing's Buffer access was revoked meanwhile
    decide(env, parent, approve=True)

    assert env.drain(model) == 4

    assert problems == []
    children = {child["dot"]: child for child in env.tasks.children(parent["id"])}
    assert children[scout]["state"] == "completed"
    assert children[spark]["state"] == "blocked"
    assert children[spark]["error"] == "Reconnect Buffer to allow actions."
    assert env.providers.created == []
    [reply] = env.functions.replies
    assert reply["body"] == "\n\n".join(
        [
            CONSOLIDATED + "\n- Scout: " + RESEARCH_REPORT,
            f"Spark's part did not complete (blocked): {CAMPAIGN_PART}",
        ]
    )
    assert env.tasks.get(parent["id"])["state"] == "completed"
    assert [r["task"] for r in rows(env, "part_done")] == [children[scout]["id"]]
    assert [r["task"] for r in rows(env, "task_blocked")] == [children[spark]["id"]]


def test_scenario_d_a_rejected_delegation_continues_alone(env):
    parent, _, _, model, problems = start_launch(env)
    decide(env, parent, approve=False)

    assert env.drain(model) == 1

    assert problems == []
    assert env.tasks.children(parent["id"]) == []
    [approval] = approvals(env, parent["id"])
    assert approval["state"] == "rejected"
    last = model.turns(parent["id"])[-1]
    assert outputs(last)["call_delegate"] == CONTINUE_ALONE
    assert "delegate" not in last["functions"]
    [reply] = env.functions.replies
    assert reply["body"] == ALONE
    assert env.tasks.get(parent["id"])["state"] == "completed"
    assert rows(env, "delegated") == [] and rows(env, "part_done") == []
    assert env.providers.seen == []


# ---------------------------------------------------------------- Duplicate topic

HOLDER_TITLE = "Private pricing scan for the board"
DUPLICATE_REPLY = (
    "Scout is already working on this (a teammate's task). I didn't start it again, so you "
    "can follow up there."
)


def test_duplicate_topic_is_not_started_twice_until_the_first_task_ends(env):
    scout = env.bud("Scout", "Research · Watch competitors")
    ledger = env.bud("Ledger", "Finance · Watch revenue and refunds")
    env.connect(scout, "notion", COMPETITOR_PAGE, NOTION_TOKEN, owner=env.other)
    env.connect(ledger, "notion", PRICING_PAGE, NOTION_TOKEN)
    meanwhile = []
    seen_meanwhile = {}

    def research(seen):
        done, made = outputs(seen), called(seen)
        if "call_assess" not in made:
            return assess("best_fit", "Pricing research is mine.", "competitor pricing")
        while meanwhile:  # another worker picks up a task while this one is running
            meanwhile.pop()()
        if "call_read" not in made:
            # Both pages are workspace connections, so each Bud names the one it reads.
            return call("notion__read_page", {"resource": COMPETITOR_PAGE}, "call_read")
        return finish(notes_report(done["call_read"]))

    def finance(seen):
        done, made = outputs(seen), called(seen)
        if "call_assess" not in made:
            return assess("best_fit", "Pricing is finance work.", "Competitor pricing")
        if "call_read" not in made:
            return call("notion__read_page", {"resource": PRICING_PAGE}, "call_read")
        return finish(notes_report(done["call_read"]))

    model = TeamModel({scout: research, ledger: finance})

    def second_task():
        holder = env.tasks.get(first["id"])
        seen_meanwhile["holder"] = (holder["state"], holder["topic"])
        before = len(env.providers.seen)
        task = env.assign(ledger, "Competitor prices", "What do our competitors charge?")
        seen_meanwhile["task"] = task
        seen_meanwhile["ran"] = bud_worker.run_once(env.deps(model), OTHER_WORKER)
        seen_meanwhile["requests"] = env.providers.seen[before:]

    # A teammate's task holds the topic while it runs.
    first = env.assign(scout, HOLDER_TITLE, "Scan competitor pricing pages", who=env.other)
    meanwhile.append(second_task)
    assert env.drain(model) == 1

    assert seen_meanwhile["holder"] == ("running", "competitor-pricing")
    assert seen_meanwhile["ran"] is True
    duplicate = env.tasks.get(seen_meanwhile["task"]["id"])
    # The second task replied that it is already handled, without tools or the private title.
    assert seen_meanwhile["requests"] == []
    assert env.tasks.steps(duplicate["id"]) == []
    [turn] = model.turns(duplicate["id"])
    assert turn["functions"] == ["assess"]
    assert duplicate["state"] == "completed" and duplicate["topic"] is None
    assert duplicate["handoff"] == {
        "target": scout,
        "request": "What do our competitors charge?",
        "context": "Already being handled: a teammate's task",
    }
    [reply] = [r for r in env.functions.replies if r["reply_to"] == duplicate["reply_to"]]
    assert reply["body"] == DUPLICATE_REPLY
    assert HOLDER_TITLE not in json.dumps(env.functions.replies)
    [avoided] = rows(env, "duplicate_avoided")
    assert avoided["task"] == duplicate["id"]
    assert avoided["summary"] == "Already being handled by Scout: a teammate's task"
    # The first task carried on and finished.
    holder = env.tasks.get(first["id"])
    assert holder["state"] == "completed"
    assert env.tasks.steps(first["id"])[0]["tool"] == "notion.read_page"

    # Once it has ended, the same topic can be worked on again.
    again = env.assign(ledger, "Competitor prices again", "What do competitors charge now?")
    assert env.drain(model) == 1

    done = env.tasks.get(again["id"])
    assert done["state"] == "completed" and done["topic"] == "competitor-pricing"
    assert [(s["tool"], s["state"]) for s in env.tasks.steps(again["id"])] == [
        ("notion.read_page", "done")
    ]
    assert done["result"] == {"report": "Our pricing (Notion): Starter $24/month; Team $49/month"}
    assert len(rows(env, "duplicate_avoided")) == 1
