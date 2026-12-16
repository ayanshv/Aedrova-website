from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import pytest
from cryptography.fernet import Fernet
from sqlalchemy.exc import DBAPIError

from aedrova_site.bud_tasks.authority import Authority, denial
from aedrova_site.store import Denied, Store


class FakeFunctions:
    """Stands in for the Supabase backend functions on SQLite."""

    def __init__(self):
        self.roles, self.buds, self.messages, self.team_calls = {}, {}, {}, []
        self.reports = {}
        self.channel_messages, self.channel_states, self.channel_replies = {}, [], {}

    def bud_team_for_backend(self, workspace):
        self.team_calls.append(workspace)
        return [
            {"id": bud["id"], "name": bud["name"], "role": bud.get("role")}
            for bud in self.buds.values()
            if bud["workspace_id"] == workspace and not bud.get("deleted")
        ]

    def bud_task_authority(self, workspace, user, dot):
        bud = self.buds.get(dot)
        if bud is not None and bud["workspace_id"] != workspace:
            bud = None
        return {"role": self.roles.get((workspace, user)), "bud": bud}

    def post_bud_monitor_report(self, id, workspace, dot, owner, body, avatar):
        existing = self.reports.get(id)
        if existing is not None:
            if existing["body"] != body:
                raise Denied("This reply was already posted differently.")
            return id
        self.reports[id] = {
            "workspace": workspace,
            "dot": dot,
            "owner": owner,
            "body": body,
            "avatar": avatar,
        }
        return id

    def bud_channel_access(self, workspace, user, prompt):
        message = self.channel_messages.get(prompt)
        if message is None or message["workspace"] != workspace:
            return None
        member = self.roles.get((workspace, user)) in ("owner", "admin", "member")
        return {
            "channel": message["channel"],
            "thread": message.get("thread"),
            "sender": message["sender"],
            "unsent": bool(message.get("unsent")),
            "readable": member and user in message["readers"],
        }

    def set_bud_channel_task(self, task, workspace, dot, user, prompt, state):
        self.channel_states.append((task, state))

    def post_bud_channel_reply(self, id, workspace, dot, user, prompt, body, avatar, cards):
        if id in self.channel_replies:
            return id
        self.channel_replies[id] = {
            "workspace": workspace,
            "dot": dot,
            "user": user,
            "prompt": prompt,
            "body": body,
            "avatar": avatar,
            "cards": cards,
        }
        return id

    def post_bud_task_reply(self, id, workspace, dot, user, reply_to, body):
        if id in self.messages:
            return id
        self.messages[id] = {
            "workspace": workspace,
            "dot": dot,
            "user": user,
            "reply_to": reply_to,
            "body": body,
        }
        return id


@pytest.fixture
def setup(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'authority.db'}", Fernet.generate_key().decode())
    functions = FakeFunctions()
    workspace, user, dot = str(uuid4()), str(uuid4()), str(uuid4())
    functions.roles[(workspace, user)] = "member"
    functions.buds[dot] = {"id": dot, "workspace_id": workspace, "name": "Builder"}
    return Authority(store, functions=functions), functions, workspace, user, dot


def test_check_returns_the_bud_for_a_member(setup):
    authority, _, workspace, user, dot = setup
    assert authority.check(workspace, user, dot)["name"] == "Builder"


def test_check_blocks_removed_member(setup):
    authority, functions, workspace, user, dot = setup
    del functions.roles[(workspace, user)]
    with pytest.raises(Denied, match="You are no longer a member of this workspace."):
        authority.check(workspace, user, dot)
    functions.roles[(workspace, user)] = "guest"
    with pytest.raises(Denied, match="You are no longer a member of this workspace."):
        authority.check(workspace, user, dot)


def test_check_blocks_deleted_bud(setup):
    authority, functions, workspace, user, dot = setup
    del functions.buds[dot]
    with pytest.raises(Denied, match="This Bud is no longer available."):
        authority.check(workspace, user, dot)
    functions.buds[dot] = {"id": dot, "workspace_id": str(uuid4()), "name": "Elsewhere"}
    with pytest.raises(Denied, match="This Bud is no longer available."):
        authority.check(workspace, user, dot)


def test_can_approve_assigner_owner_admin_not_member(setup):
    authority, functions, workspace, assigner, _ = setup
    owner, admin, member, outsider = (str(uuid4()) for _ in range(4))
    functions.roles.update(
        {(workspace, owner): "owner", (workspace, admin): "admin", (workspace, member): "member"}
    )
    assert authority.can_approve(workspace, assigner, assigner) is True
    assert authority.can_approve(workspace, owner, assigner) is True
    assert authority.can_approve(workspace, admin, assigner) is True
    assert authority.can_approve(workspace, member, assigner) is False
    assert authority.can_approve(workspace, outsider, assigner) is False
    assert authority.role(workspace, admin) == "admin"
    assert authority.role(workspace, outsider) is None
    del functions.roles[(workspace, assigner)]
    assert authority.can_approve(workspace, assigner, assigner) is False
    assert authority.can_approve(workspace, admin, assigner) is False


def test_post_reply_is_idempotent(setup):
    authority, functions, workspace, user, dot = setup
    question = str(uuid4())
    task = {
        "id": str(uuid4()),
        "workspace": workspace,
        "dot": dot,
        "assigned_by": user,
        "reply_to": question,
        "result": {"report": "  Two pull requests need review.  "},
    }
    first = authority.post_reply(task)
    second = authority.post_reply(dict(task))
    assert first == second
    assert UUID(first)
    assert list(functions.messages) == [first]
    assert functions.messages[first] == {
        "workspace": workspace,
        "dot": dot,
        "user": user,
        "reply_to": question,
        "body": "Two pull requests need review.",
    }
    other = authority.post_reply({**task, "id": str(uuid4())})
    assert other != first


def test_post_reply_takes_an_explicit_report_and_bounds_it(setup):
    authority, functions, workspace, user, dot = setup
    task = {
        "id": str(uuid4()),
        "workspace": workspace,
        "dot": dot,
        "assigned_by": user,
        "reply_to": str(uuid4()),
    }
    reply = authority.post_reply(task, "x" * 9000)
    assert len(functions.messages[reply]["body"]) == 8000
    with pytest.raises(ValueError):
        authority.post_reply({**task, "id": str(uuid4())}, "   ")


def test_sqlite_without_functions_refuses(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'plain.db'}", Fernet.generate_key().decode())
    with pytest.raises(RuntimeError):
        Authority(store).check(str(uuid4()), str(uuid4()), str(uuid4()))


class PgError(Exception):
    def __init__(self, sqlstate):
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    ("sqlstate", "message"),
    [
        ("42501", "You are no longer a member of this workspace."),
        ("P0002", "This Bud is no longer available."),
        ("22023", "This reply could not be posted. Remove any credentials and keep it shorter."),
        ("55000", "The question for this reply is no longer available."),
        ("23505", "This reply was already posted differently."),
        ("AB404", "This workspace has no #general conversation to post in."),
    ],
)
def test_database_refusals_become_denials(sqlstate, message):
    error = DBAPIError("SELECT 1", {}, PgError(sqlstate))
    assert str(denial(error)) == message


def test_unexpected_database_errors_are_not_denials():
    assert denial(DBAPIError("SELECT 1", {}, PgError("40001"))) is None
    # Postgres's built-in too_many_rows must never read as "no #general".
    assert denial(DBAPIError("SELECT 1", {}, PgError("P0003"))) is None


class RecordingStore:
    """A Postgres-shaped store that records the SQL the authority executes."""

    def __init__(self, answer):
        self.answer, self.calls = answer, []
        self.engine = type("Engine", (), {"dialect": type("Dialect", (), {"name": "postgresql"})})

    def tx(self, *, write=True):
        store = self

        class Db:
            def execute(self, statement, params):
                store.calls.append((str(statement), params, write))
                return type("Result", (), {"scalar_one": lambda _: store.answer})()

        class Context:
            def __enter__(self):
                return Db()

            def __exit__(self, *exc):
                return False

        return Context()


def test_postgres_calls_the_backend_functions_with_bound_parameters():
    workspace, user, dot, task, question = (str(uuid4()) for _ in range(5))
    store = RecordingStore({"role": "admin", "bud": {"id": dot, "workspace_id": workspace}})
    assert Authority(store).check(workspace, user, dot)["id"] == dot
    sql, params, write = store.calls[-1]
    assert sql == (
        "SELECT public.bud_task_authority(CAST(:workspace AS uuid), CAST(:user AS uuid), "
        "CAST(:dot AS uuid))"
    )
    assert params == {"workspace": workspace, "user": user, "dot": dot} and write is False
    store.answer = "ignored"
    Authority(store).post_reply(
        {
            "id": task,
            "workspace": workspace,
            "dot": dot,
            "assigned_by": user,
            "reply_to": question,
        },
        "Done'; --",
    )
    sql, params, write = store.calls[-1]
    assert sql.startswith("SELECT public.post_bud_task_reply(CAST(:id AS uuid), ")
    assert sql.endswith("CAST(:user AS uuid), CAST(:reply_to AS uuid), CAST(:body AS text))")
    assert params["body"] == "Done'; --" and params["user"] == user and write is True
    assert params["reply_to"] == question


def test_post_reply_refuses_a_task_without_a_question(setup):
    authority, functions, workspace, user, dot = setup
    task = {"id": str(uuid4()), "workspace": workspace, "dot": dot, "assigned_by": user}
    for missing in (task, {**task, "reply_to": None}):
        with pytest.raises(ValueError, match="no question"):
            authority.post_reply(missing, "Done")
    assert functions.messages == {}


def test_team_uses_backend_function_and_hides_deleted(setup):
    authority, functions, workspace, _, dot = setup
    gone, elsewhere = str(uuid4()), str(uuid4())
    functions.buds[dot]["role"] = "builder"
    functions.buds[gone] = {"id": gone, "workspace_id": workspace, "name": "Old", "deleted": True}
    functions.buds[elsewhere] = {"id": elsewhere, "workspace_id": str(uuid4()), "name": "Other"}
    assert authority.team(workspace) == [{"id": dot, "name": "Builder", "role": "builder"}]
    assert functions.team_calls == [workspace]

    store = RecordingStore([{"id": dot, "name": "Builder", "role": "builder"}])
    assert Authority(store).team(workspace) == [{"id": dot, "name": "Builder", "role": "builder"}]
    sql, params, write = store.calls[-1]
    assert sql == "SELECT public.bud_team_for_backend(CAST(:workspace AS uuid))"
    assert params == {"workspace": workspace} and write is False
    store.answer = None
    assert Authority(store).team(workspace) == []


def test_post_monitor_report_is_idempotent(setup):
    authority, functions, workspace, user, dot = setup
    task = {"id": str(uuid4()), "workspace": workspace, "dot": dot, "assigned_by": user}
    first = authority.post_monitor_report(task, "  Ledger — Daily update\nNo changes.  ")
    again = authority.post_monitor_report(dict(task), "Ledger — Daily update\nNo changes.")
    assert first == again
    assert first == str(uuid5(NAMESPACE_URL, f"aedrova:bud-monitor-report:{task['id']}"))
    assert first != authority.post_reply({**task, "reply_to": str(uuid4())}, "x")
    assert functions.reports == {
        first: {
            "workspace": workspace,
            "dot": dot,
            "owner": user,
            "body": "Ledger — Daily update\nNo changes.",
            "avatar": {},
        }
    }
    with pytest.raises(Denied, match="This reply was already posted differently."):
        authority.post_monitor_report(task, "A different report")
    other = authority.post_monitor_report({**task, "id": str(uuid4())}, "x" * 9000)
    assert other != first and len(functions.reports[other]["body"]) == 8000
    with pytest.raises(ValueError):
        authority.post_monitor_report({**task, "id": str(uuid4())}, "   ")


def test_postgres_posts_the_monitor_report_with_a_jsonb_avatar():
    workspace, user, dot, task = (str(uuid4()) for _ in range(4))
    store = RecordingStore("ignored")
    Authority(store).post_monitor_report(
        {"id": task, "workspace": workspace, "dot": dot, "assigned_by": user}, "Done'; --"
    )
    sql, params, write = store.calls[-1]
    assert sql == (
        "SELECT public.post_bud_monitor_report(CAST(:id AS uuid), CAST(:workspace AS uuid), "
        "CAST(:dot AS uuid), CAST(:owner AS uuid), CAST(:body AS text), "
        "CAST(:avatar AS jsonb))"
    )
    assert params["body"] == "Done'; --" and params["owner"] == user
    assert params["avatar"] == "{}" and write is True
