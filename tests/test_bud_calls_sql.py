"""Migration 202612200001 against a real throwaway Postgres (needs the pgserver dev package)."""

import json
from pathlib import Path
from uuid import uuid4

import pytest

pgserver = pytest.importorskip("pgserver")
psycopg = pytest.importorskip("psycopg")

ROOT = Path(__file__).resolve().parent.parent
MIGRATION = ROOT / "supabase/migrations/202612200001_personal_bud_calls.sql"
STUB = ROOT / "tests/fixtures/sql/bud_calls_stub.sql"


class Refused(Exception):
    def __init__(self, error):
        super().__init__(str(error))
        self.code, self.message = error.sqlstate, str(error).splitlines()[0]


class Db:
    def __init__(self, uri):
        self.uri = uri

    def admin(self, sql, *args):
        with psycopg.connect(self.uri, autocommit=True) as conn:
            cur = conn.execute(sql, args or None)
            return cur.fetchall() if cur.description else None

    def as_user(self, user, sql, *args):
        """Run as ``authenticated`` with the person's id, as PostgREST does."""
        with psycopg.connect(self.uri) as conn:
            conn.execute("set role authenticated")
            conn.execute("select set_config('request.jwt.claim.sub', %s, false)", (str(user),))
            try:
                cur = conn.execute(sql, args or None)
                return cur.fetchall() if cur.description else None
            except psycopg.errors.Error as error:
                raise Refused(error) from error

    def rpc(self, user, name, data):
        keys = ", ".join(f"{key} := %s" for key in data)
        values = [json.dumps(v) if isinstance(v, dict) else v for v in data.values()]
        rows = self.as_user(user, f"select public.{name}({keys})", *values)
        return rows[0][0]


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    server = pgserver.get_server(tmp_path_factory.mktemp("pg"))
    database = Db(server.get_uri())
    database.admin(STUB.read_text())
    database.admin(MIGRATION.read_text())
    yield database
    server.cleanup()


class World:
    pass


@pytest.fixture
def w(db):
    world = World()
    world.db = db
    world.ws, world.general, world.secret = uuid4(), uuid4(), uuid4()
    names = {"owner": "Ada Lovelace", "teammate": "Grace Hopper", "guest": "Gus", "other": "Zed"}
    for key, name in names.items():
        setattr(world, key, uuid4())
        db.admin(
            "insert into auth.users(id,email,raw_user_meta_data) values(%s,%s,%s)",
            getattr(world, key),
            key + "@example.com",
            json.dumps({"full_name": name}),
        )
    db.admin("insert into public.workspaces(id,name) values(%s,'W')", world.ws)
    for key, role in (("owner", "member"), ("teammate", "member"), ("guest", "guest")):
        db.admin(
            "insert into public.workspace_members values(%s,%s,%s)",
            world.ws,
            getattr(world, key),
            role,
        )
        db.admin(
            "insert into aedrova_private.personal_buds(workspace_id,user_id) values(%s,%s)",
            world.ws,
            getattr(world, key),
        )
    db.admin(
        "insert into public.channels(id,workspace_id,name) values(%s,%s,'general')",
        world.general,
        world.ws,
    )
    db.admin(
        "insert into public.channels(id,workspace_id,name,private) values(%s,%s,'secret',true)",
        world.secret,
        world.ws,
    )
    db.admin(
        "insert into public.channel_members values(%s,%s,%s)",
        world.ws,
        world.secret,
        world.teammate,
    )
    world.bud = {
        key: db.admin(
            "select id from aedrova_private.personal_buds where user_id=%s", getattr(world, key)
        )[0][0]
        for key in ("owner", "teammate", "guest")
    }
    return world


def create(w, user=None, **extra):
    data = {
        "p_id": uuid4(),
        "p_workspace": w.ws,
        "p_channel": w.general,
        "p_bud": w.bud["owner"],
        "p_prompt": "Write the weekly report",
        **extra,
    }
    return w.db.rpc(user or w.owner, "create_bud_call", {k: str(v) for k, v in data.items()})


def ready(w):
    call = create(w)
    return w.db.rpc(w.owner, "set_bud_call_draft", {"p_id": call["id"], "p_draft": "Draft text"})


def refused(fn, code):
    with pytest.raises(Refused) as error:
        fn()
    assert error.value.code == code
    return error.value.message


def test_migration_is_safe_to_rerun(db):
    db.admin(MIGRATION.read_text())
    db.admin(MIGRATION.read_text())


def test_owner_creates_call_in_drafting(w):
    call = create(w)
    assert call["state"] == "drafting" and call["draft"] is None
    assert call["owner"] == str(w.owner) and call["prompt"] == "Write the weekly report"


def test_create_is_idempotent_and_refuses_reused_ids(w):
    first = create(w, p_id=uuid4())
    again = create(w, p_id=first["id"])
    assert again["id"] == first["id"]
    refused(lambda: create(w, p_id=first["id"], p_prompt="Something else"), "23505")


def test_only_the_owner_can_call_a_personal_bud(w):
    message = refused(lambda: create(w, w.teammate), "BC403")
    assert message == "Only Ada Lovelace can call this Bud"
    refused(lambda: create(w, w.teammate, p_bud=w.bud["guest"]), "BC403")
    assert (
        w.db.admin("select count(*) from aedrova_private.bud_calls where owner_id=%s", w.teammate)[
            0
        ][0]
        == 0
    )


def test_guest_cannot_call_even_their_own_bud(w):
    refused(lambda: create(w, w.guest, p_bud=w.bud["guest"]), "42501")


def test_channel_membership_is_required(w):
    refused(lambda: create(w, p_channel=w.secret), "42501")  # owner is not in #secret
    refused(lambda: create(w, p_channel=uuid4()), "42501")


def test_unknown_bud_and_bad_prompt(w):
    refused(lambda: create(w, p_bud=uuid4()), "P0002")
    refused(lambda: create(w, p_prompt="   "), "22023")
    refused(lambda: create(w, p_prompt="x" * 4001), "22023")
    refused(lambda: create(w, p_prompt="use sk-ant-" + "a" * 30), "22023")


def test_draft_is_private_to_the_owner(w):
    call = ready(w)
    assert w.db.rpc(w.owner, "bud_call", {"p_id": call["id"]})["draft"] == "Draft text"
    refused(lambda: w.db.rpc(w.teammate, "bud_call", {"p_id": call["id"]}), "P0002")
    refused(lambda: w.db.rpc(w.teammate, "post_bud_call", {"p_id": call["id"]}), "P0002")
    refused(lambda: w.db.rpc(w.teammate, "discard_bud_call", {"p_id": call["id"]}), "P0002")
    refused(
        lambda: w.db.rpc(w.teammate, "set_bud_call_draft", {"p_id": call["id"], "p_draft": "x"}),
        "P0002",
    )
    # Row-level security as well: direct reads return only the reader's own rows.
    seen = w.db.as_user(
        w.teammate, "select count(*) from aedrova_private.bud_calls where id=%s", call["id"]
    )[0][0]
    assert seen == 0
    assert (
        w.db.as_user(
            w.owner, "select draft from aedrova_private.bud_calls where id=%s", call["id"]
        )[0][0]
        == "Draft text"
    )
    # Nothing is in the channel before Post.
    assert w.db.as_user(w.teammate, "select count(*) from public.agent_reply_history")[0][0] == 0
    assert (
        w.db.admin("select count(*) from public.bud_call_posts where call_id=%s", call["id"])[0][0]
        == 0
    )


def test_cannot_post_before_ready_or_after_discard(w):
    call = create(w)
    refused(lambda: w.db.rpc(w.owner, "post_bud_call", {"p_id": call["id"]}), "55000")
    w.db.rpc(w.owner, "set_bud_call_draft", {"p_id": call["id"], "p_draft": "D"})
    gone = w.db.rpc(w.owner, "discard_bud_call", {"p_id": call["id"]})
    assert gone["state"] == "discarded" and gone["draft"] is None
    assert w.db.rpc(w.owner, "discard_bud_call", {"p_id": call["id"]})["state"] == "discarded"
    refused(lambda: w.db.rpc(w.owner, "post_bud_call", {"p_id": call["id"]}), "55000")


def test_failed_call(w):
    call = create(w)
    failed = w.db.rpc(
        w.owner,
        "set_bud_call_draft",
        {"p_id": call["id"], "p_draft": None, "p_error": "Gmail is not connected"},
    )
    assert failed["state"] == "failed" and failed["error"] == "Gmail is not connected"
    refused(lambda: w.db.rpc(w.owner, "post_bud_call", {"p_id": call["id"]}), "55000")


def test_post_writes_one_attributed_message_and_is_idempotent(w):
    call = ready(w)
    posted = w.db.rpc(w.owner, "post_bud_call", {"p_id": call["id"]})
    again = w.db.rpc(w.owner, "post_bud_call", {"p_id": call["id"]})
    assert posted["state"] == again["state"] == "posted" and posted["reply"] == again["reply"]
    rows = w.db.admin(
        "select agent_name,author_id,body,shared,channel_id from public.agent_reply_history"
    )
    mine = [r for r in rows if r[1] == w.owner]
    assert mine == [("Ada Lovelace's Bud", w.owner, "Draft text", True, w.general)]
    wakes = w.db.admin("select count(*) from aedrova_private.wakes where channel_id=%s", w.general)[
        0
    ][0]
    assert wakes >= 1
    refused(lambda: w.db.rpc(w.owner, "discard_bud_call", {"p_id": call["id"]}), "55000")


def test_channel_members_read_the_post_but_never_the_call(w):
    call = ready(w)
    w.db.rpc(w.owner, "post_bud_call", {"p_id": call["id"]})
    visible = w.db.as_user(w.teammate, "select agent_name,body from public.agent_reply_history")
    assert ("Ada Lovelace's Bud", "Draft text") in visible
    assert w.db.as_user(w.teammate, "select count(*) from aedrova_private.bud_calls")[0][0] == 0


def test_owner_who_loses_the_channel_cannot_post(w):
    call = ready(w)
    w.db.admin("update public.workspace_members set role='guest' where user_id=%s", w.owner)
    refused(lambda: w.db.rpc(w.owner, "post_bud_call", {"p_id": call["id"]}), "42501")
    w.db.admin("update public.workspace_members set role='member' where user_id=%s", w.owner)


def test_mention_check(w):
    owner = w.db.rpc(
        w.owner, "bud_mention_check", {"p_workspace": str(w.ws), "p_bud": str(w.bud["owner"])}
    )
    assert owner == {"bud": True, "allowed": True}
    other = w.db.rpc(
        w.teammate, "bud_mention_check", {"p_workspace": str(w.ws), "p_bud": str(w.bud["owner"])}
    )
    assert other["allowed"] is False
    assert other["notice"] == "Only Ada Lovelace can call this Bud."
    none = w.db.rpc(w.owner, "bud_mention_check", {"p_workspace": str(w.ws), "p_bud": str(uuid4())})
    assert none == {"bud": False}
    refused(
        lambda: w.db.rpc(
            w.other, "bud_mention_check", {"p_workspace": str(w.ws), "p_bud": str(w.bud["owner"])}
        ),
        "42501",
    )
