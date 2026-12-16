"""Starting a Bud task from a channel mention: the route, its checks and the background."""

from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from test_bud_authority import FakeFunctions

from aedrova_site.app import create_app
from aedrova_site.bud_tasks.authority import Authority
from aedrova_site.config import Config
from aedrova_site.store import Denied

REQUEST = 'create a new google document with the text "hello world"'


class Env:
    pass


@pytest.fixture
def env(tmp_path):
    app = create_app(Config(database=f"sqlite:///{tmp_path / 'channel.db'}"))
    app.state.config.bud_tasks_enabled = True
    app.state.config.bud_channel_tasks = True
    e = Env()
    e.app, e.workspace, e.dot, e.channel = app, str(uuid4()), str(uuid4()), str(uuid4())
    e.asker, e.other, e.admin, e.guest = (str(uuid4()) for _ in range(4))
    e.functions = FakeFunctions()
    for user, role in ((e.asker, "member"), (e.other, "member"), (e.admin, "admin")):
        e.functions.roles[(e.workspace, user)] = role
    e.functions.buds[e.dot] = {"id": e.dot, "workspace_id": e.workspace, "name": "Pebble"}
    app.state.bud_tasks.authority = Authority(app.state.store, functions=e.functions)
    e.rows, e.reads, e.tick = [], [], [0]

    def say(sender, body, *, parent=None, channel=None, unsent=None):
        e.tick[0] += 1
        row = {
            "id": str(uuid4()),
            "channel_id": channel or e.channel,
            "sender_id": sender,
            "parent_id": parent,
            "body": body,
            "created_at": f"2026-12-15T10:{e.tick[0]:02d}:00+00:00",
            "unsent_at": unsent,
        }
        e.rows.append(row)
        e.functions.channel_messages[row["id"]] = {
            "workspace": e.workspace,
            "channel": row["channel_id"],
            "thread": parent,
            "sender": sender,
            "unsent": bool(unsent),
            "readers": {e.asker, e.other, e.admin},
        }
        return row

    e.say = say
    identity = app.state.identity

    def require(token, workspace, **_kwargs):
        if (workspace, token) not in e.functions.roles:
            raise Denied("You no longer have access to this workspace.")
        return {"id": token}

    def billing_context(token, workspace):
        require(token, workspace)
        return {"workspace": workspace, "billing_workspace": "bill-" + workspace, "user_id": token}

    def request(path, token, **_kwargs):
        e.reads.append(path)
        parsed = urlparse(path)
        if parsed.path != "/rest/v1/messages":
            return []
        query = {key: values[0] for key, values in parse_qs(parsed.query).items()}
        found = list(e.rows)
        if query.get("id", "").startswith("neq."):
            found = [r for r in found if r["id"] != query["id"].removeprefix("neq.")]
        elif "id" in query:
            found = [r for r in found if r["id"] == query["id"].removeprefix("eq.")]
        if "channel_id" in query:
            found = [r for r in found if r["channel_id"] == query["channel_id"].removeprefix("eq.")]
        if "created_at" in query:
            found = [r for r in found if r["created_at"] < query["created_at"].removeprefix("lt.")]
        if query.get("unsent_at") == "is.null":
            found = [r for r in found if not r["unsent_at"]]
        if query.get("parent_id") == "is.null":
            found = [r for r in found if r["parent_id"] is None]
        if "or" in query:
            thread = query["or"].split("id.eq.")[1].split(",")[0]
            found = [r for r in found if r["id"] == thread or r["parent_id"] == thread]
        found.sort(key=lambda r: r["created_at"], reverse=True)
        return found[: int(query.get("limit", 1000))]

    identity.user = lambda token: {"id": token}
    identity.require, identity.billing_context, identity.request = require, billing_context, request
    e.tasks = app.state.bud_tasks.tasks
    e.activity = app.state.bud_tasks.activity
    with TestClient(app) as client:
        e.client = client
        yield e
    app.state.store.engine.dispose()


def call(e, method, path, user, **kwargs):
    return e.client.request(method, path, headers={"authorization": "Bearer " + user}, **kwargs)


def start(e, message=None, user=None, **extra):
    body = {
        "workspace": e.workspace,
        "dot": e.dot,
        "message": message["id"] if message else e.mention["id"],
        **extra,
    }
    return call(e, "POST", "/api/buds/tasks/channel", user or e.asker, json=body)


@pytest.fixture
def mention(env):
    env.mention = env.say(env.asker, "@Pebble " + REQUEST)
    return env.mention


def test_a_mention_starts_one_channel_task(env, mention):
    first, again = start(env), start(env)
    assert first.status_code == 200, first.text
    task = first.json()["task"]
    assert again.json()["task"]["id"] == task["id"]
    assert task["origin"] == "channel" and task["channel"] == env.channel
    assert task["request"] == REQUEST and task["thread"] is None
    assert "background" not in task and "avatar" not in task
    stored = env.tasks.get(task["id"])
    assert stored["reply_to"] == mention["id"] and stored["assigned_by"] == env.asker
    assert stored["billing_workspace"] == "bill-" + env.workspace
    rows = env.activity.recent(env.workspace, env.other, channels=[env.channel])
    assert [(r["kind"], r["visible_to"]) for r in rows] == [
        ("task_assigned", "channel:" + env.channel)
    ]
    assert env.activity.recent(env.workspace, env.other) == []


def test_a_thread_mention_keeps_its_thread_and_the_avatar(env):
    root = env.say(env.other, "Anyone free?")
    reply = env.say(env.asker, "@pebble " + REQUEST, parent=root["id"])
    avatar = {"appearance": "finance"}
    task = start(env, reply, avatar=avatar).json()["task"]
    assert task["thread"] == root["id"]
    assert env.tasks.get(task["id"])["avatar"] == avatar


def test_the_feature_flag_gates_the_route(env, mention):
    env.app.state.config.bud_channel_tasks = False
    assert start(env).status_code == 404
    features = call(env, "GET", "/api/buds/features", env.asker).json()
    assert features["channel_tasks"] is False
    env.app.state.config.bud_channel_tasks = True
    assert call(env, "GET", "/api/buds/features", env.asker).json()["channel_tasks"] is True


def test_only_the_sender_may_ask_for_work(env, mention):
    assert start(env, user=env.other).status_code == 403


def test_an_unsent_mention_is_refused(env):
    gone = env.say(env.asker, "@Pebble " + REQUEST, unsent="2026-12-15T11:00:00+00:00")
    assert start(env, gone).status_code == 403


def test_a_reader_who_lost_the_channel_is_refused(env, mention):
    env.functions.channel_messages[mention["id"]]["readers"].discard(env.asker)
    assert start(env).status_code == 403


def test_a_message_not_saved_yet_asks_to_retry(env, mention):
    unknown = start(env, {"id": str(uuid4())})
    assert unknown.status_code == 409
    assert unknown.json() == {"error": "That message is still being sent."}
    env.functions.channel_messages[mention["id"]]["workspace"] = str(uuid4())
    assert start(env).status_code == 409


def test_an_empty_or_too_long_or_secret_request_is_refused(env):
    assert start(env, env.say(env.asker, "@Pebble")).status_code == 403
    assert start(env, env.say(env.asker, "@Pebble " + "x" * 4001)).status_code == 403
    secret = env.say(env.asker, "@Pebble use s" + "k_live_" + "a" * 24)
    assert start(env, secret).status_code == 403
    assert env.tasks.listing(env.workspace, env.asker) == []


def test_background_is_the_recent_messages_of_that_conversation(env):
    for index in range(25):
        env.say(env.other, f"earlier {index}")
    env.say(env.other, "unsent one", unsent="2026-12-15T11:00:00+00:00")
    env.say(env.other, "elsewhere", channel=str(uuid4()))
    env.say(env.other, "Key s" + "k_live_" + "b" * 24)
    mention = env.say(env.asker, "@Pebble " + REQUEST)
    env.say(env.other, "later than the mention")
    task = env.tasks.get(start(env, mention).json()["task"]["id"])
    background = env.tasks.background(task["id"])
    texts = [m["body"] for m in background]
    assert len(background) == 20 and texts[-1] == "earlier 24"
    assert texts[0] == "earlier 5"  # oldest first
    assert all("unsent" not in t and "elsewhere" not in t and "k_live" not in t for t in texts)
    assert "later than the mention" not in texts and REQUEST not in " ".join(texts)
    assert {m["author"] for m in background} == {"Teammate"}


def test_background_is_cut_to_the_limit_and_names_the_asker(env):
    env.say(env.asker, "a" * 5000)
    env.say(env.other, "b" * 5000)
    task = env.tasks.get(start(env, env.say(env.asker, "@Pebble " + REQUEST)).json()["task"]["id"])
    background = env.tasks.background(task["id"])
    assert sum(len(m["body"]) for m in background) <= 8000
    assert background[-1]["body"].startswith("b") and background[-1]["author"] == "Teammate"
    assert all(m["author"] in ("You", "Teammate") for m in background)


def test_a_thread_task_reads_only_its_thread(env):
    root = env.say(env.other, "thread root")
    env.say(env.other, "in the channel, not the thread")
    env.say(env.other, "thread reply", parent=root["id"])
    reply = env.say(env.asker, "@Pebble " + REQUEST, parent=root["id"])
    task = start(env, reply).json()["task"]
    texts = [m["body"] for m in env.tasks.background(task["id"])]
    assert texts == ["thread root", "thread reply"]


def test_an_admin_outside_the_channel_cannot_see_or_decide_its_task(env, mention):
    task = start(env).json()["task"]
    env.functions.channel_messages[mention["id"]]["readers"].discard(env.admin)
    assert call(env, "GET", f"/api/buds/tasks/{task['id']}", env.admin).status_code == 404
    assert call(env, "POST", f"/api/buds/tasks/{task['id']}/cancel", env.admin).status_code == 404
    listed = call(env, "GET", "/api/buds/tasks", env.admin, params={"workspace": env.workspace})
    assert listed.json()["items"] == []
    env.functions.channel_messages[mention["id"]]["readers"].add(env.admin)
    assert call(env, "GET", f"/api/buds/tasks/{task['id']}", env.admin).status_code == 200
    listed = call(env, "GET", "/api/buds/tasks", env.admin, params={"workspace": env.workspace})
    assert [t["id"] for t in listed.json()["items"]] == [task["id"]]


def test_channel_tasks_require_bud_tasks():
    config = Config(database="sqlite://", bud_channel_tasks=True, bud_tasks_enabled=False)
    with pytest.raises(ValueError, match="Channel Bud tasks require Bud tasks."):
        config.validate()


def published(e):
    return [state for _, state in e.functions.channel_states]


def test_creating_a_channel_task_publishes_queued(env, mention):
    task = start(env).json()["task"]
    assert env.functions.channel_states == [(task["id"], "queued")]
    start(env)  # a retry makes no second task and publishes nothing new
    assert len(env.functions.channel_states) == 1


def test_a_run_publishes_each_public_state_once(env, mention):
    task = start(env).json()["task"]["id"]
    env.tasks.transition(task, "planning")
    env.tasks.transition(task, "running")
    env.tasks.request_approval(task, 1, "Close issue #4")
    approval = env.tasks.pending_approval(task)
    env.tasks.decide(approval["id"], env.asker, True)
    env.tasks.transition(task, "waiting_for_app")
    env.tasks.cancel(task, env.asker)
    assert published(env) == [
        "queued",
        "working",
        "needs_approval",
        "working",
        "needs_app",
        "stopped",
    ]


def test_completed_failed_and_blocked_publish_done_and_failed(env):
    done = start(env, env.say(env.asker, "@Pebble " + REQUEST)).json()["task"]["id"]
    env.tasks.transition(done, "running")
    env.tasks.transition(done, "completed", result={"report": "Made it."})
    broken = start(env, env.say(env.asker, "@Pebble " + REQUEST)).json()["task"]["id"]
    env.tasks.transition(broken, "running")
    env.tasks.transition(broken, "blocked", error="Waiting")
    states = dict(env.functions.channel_states)
    assert states[done] == "done" and states[broken] == "failed"


def test_a_private_chat_task_publishes_nothing(env):
    env.functions.roles[(env.workspace, env.asker)] = "member"
    body = {
        "workspace": env.workspace,
        "dot": env.dot,
        "request": "Summarize the pull requests",
        "question": str(uuid4()),
    }
    task = call(env, "POST", "/api/buds/tasks", env.asker, json=body).json()["task"]["id"]
    env.tasks.transition(task, "running")
    env.tasks.transition(task, "completed", result={"report": "Done."})
    assert env.functions.channel_states == []


def test_a_part_waiting_for_approval_shows_on_the_parent(env, mention):
    parent = start(env).json()["task"]["id"]
    env.tasks.lease("worker-p")
    env.tasks.transition(parent, "running", worker_id="worker-p")
    parts = [{"dot": env.dot, "request": "Draft it", "title": "Draft"}]
    child = env.tasks.create_children(parent, parts, worker_id="worker-p")[0]["id"]
    env.tasks.lease("worker-c")
    env.tasks.transition(child, "running", worker_id="worker-c")
    env.tasks.request_approval(child, 1, "Edit the doc", worker_id="worker-c")
    assert published(env)[-1] == "needs_approval"
    assert {task for task, _ in env.functions.channel_states} == {parent}
    env.tasks.decide(env.tasks.pending_approval(child)["id"], env.asker, True)
    assert published(env)[-2:] == ["needs_approval", "working"]
    assert env.tasks.get(parent)["state"] == "waiting_for_children"


def test_a_refused_publish_never_undoes_the_state_change(env, mention, caplog):
    task = start(env).json()["task"]["id"]

    def refuse(**_kwargs):
        raise Denied("You are no longer a member of this workspace.")

    env.functions.set_bud_channel_task = refuse
    env.tasks.transition(task, "running")
    assert env.tasks.get(task)["state"] == "running"
    assert "no longer a member" not in caplog.text
    assert "Denied" in caplog.text
