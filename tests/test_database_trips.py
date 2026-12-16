"""Every statement, BEGIN and COMMIT waits for one journey to the database and back.

When the server and its database are in different regions each journey costs tens of
milliseconds, so a chat reply's checks are kept to a fixed number of journeys.
"""

import json
import sqlite3
import time

import pytest
from sqlalchemy import event, text
from test_access_gateway import client, upstream  # noqa: F401 - client is app's fixture
from test_openrouter import ARGS, CSRF, PATH, app  # noqa: F401 - app is a fixture

from aedrova_site import budgets
from aedrova_site import store as store_module
from aedrova_site.store import RateLimited, Store


class Trips:
    def __init__(self, engine):
        self.statements, self.commits = [], 0
        event.listen(engine, "before_cursor_execute", self.statement)
        event.listen(engine, "commit", self.commit)

    def statement(self, _conn, _cursor, sql, *_rest):
        if not sql.startswith("BEGIN"):
            self.statements.append(" ".join(sql.split()))

    def commit(self, _conn):
        self.commits += 1

    def reset(self):
        self.statements, self.commits = [], 0

    @property
    def total(self):
        # psycopg sends BEGIN and COMMIT on their own; an autocommit statement has neither.
        return len(self.statements) + 2 * self.commits


@pytest.fixture
def store(tmp_path):
    return Store(f"sqlite:///{tmp_path}/trips.sqlite3")


def test_a_rate_limit_check_is_one_trip_and_still_refuses(store):
    trips = Trips(store.engine)
    store.rate_limit("someone", limit=2)
    assert trips.total == 1
    store.rate_limit("someone", limit=2)
    with pytest.raises(RateLimited):
        store.rate_limit("someone", limit=2)
    store.rate_limit("someone else", limit=2)


def test_saving_and_reading_a_session_is_one_trip_each(store):
    trips = Trips(store.engine)
    store.session("token", {"a": 1})
    assert trips.total == 1
    trips.reset()
    assert store.session("token") == {"a": 1}
    assert trips.total == 1


def test_an_existing_wallet_is_read_without_writing(store):
    with store.tx() as db:
        assert store.wallet(db, "space")["balance"] == 0
    trips = Trips(store.engine)
    with store.tx() as db:
        assert store.wallet(db, "space")["balance"] == 0
    assert len(trips.statements) == 1


def test_window_usage_matches_the_separate_window_reads(store):
    now = int(time.time())
    with store.tx() as db:
        for name, age, base, actual in (
            ("recent", 60, 5, None),
            ("settled", 120, 7, 3),
            ("this-week", 2 * 86400, 11, None),
            ("old", 30 * 86400, 100, None),
        ):
            db.execute(
                text(
                    "INSERT INTO inference(id,run_id,period_start,amount,created,base_reserved,"
                    "credit_reserved,actual,state) VALUES(:id,'run',0,:b,:c,:b,0,:a,:s)"
                ),
                {
                    "id": name,
                    "b": base,
                    "c": now - age,
                    "a": actual,
                    "s": "pending" if actual is None else "completed",
                },
            )
            db.execute(
                text(
                    "INSERT INTO inference_attribution(id,billing_workspace,"
                    "originating_workspace,user_id,operation,bud_id) "
                    "VALUES(:id,'space','space','user','codex','')"
                ),
                {"id": name},
            )
        spans = (budgets.FIVE_HOURS, budgets.WEEK)
        assert budgets.window_usage(db, "space") == [(8, 1), (19, 2)]
        for span, (used, held) in zip(spans, budgets.window_usage(db, "space"), strict=True):
            assert used == budgets.rolling(db, "space", span)
            assert held == budgets.inflight(db, "space", span)
        assert budgets.window_usage(db, "nobody") == [(0, 0), (0, 0)]


def test_opening_a_run_and_replying_stay_within_their_trip_budgets(app, monkeypatch):  # noqa: F811
    result = {"status": "completed", "usage": {"input_tokens": 1, "output_tokens": 1, "cost": 0}}
    done = {"type": "response.completed", "response": result}
    upstream(monkeypatch, ("data: " + json.dumps(done) + "\n\n").encode())
    trips = Trips(app.app.state.store.engine)
    run = app.post("/api/runs", headers=CSRF, json=ARGS).json()
    assert trips.total <= 23, trips.statements
    assert run["limits"]["run_seconds"] == run["run_seconds"]
    assert run["limits"]["run_calls"] > 0

    trips.reset()
    response = app.post(
        PATH,
        headers={"Authorization": "Bearer " + run["token"]},
        json={"input": "Hi", "stream": True},
    )
    assert "response.completed" in response.text, response.text
    sent = next(i for i, sql in enumerate(trips.statements) if "inference_details(" in sql)
    assert sent + 1 <= 24, trips.statements[: sent + 1]
    assert trips.total <= 40, trips.statements


def test_only_a_connection_left_idle_is_checked_before_use(tmp_path, monkeypatch):
    store = Store(f"sqlite:///{tmp_path}/idle.sqlite3")
    pings = []
    real = store.engine.dialect.do_ping
    monkeypatch.setattr(
        store.engine.dialect, "do_ping", lambda conn: pings.append(conn) or real(conn)
    )
    store.rate_limit("a")
    store.rate_limit("a")
    assert pings == []
    monkeypatch.setattr(store_module, "PING_AFTER_IDLE", 0)
    store.rate_limit("a")
    assert len(pings) == 1


def test_a_connection_that_died_while_idle_is_replaced(tmp_path, monkeypatch):
    store = Store(f"sqlite:///{tmp_path}/dead.sqlite3")
    store.rate_limit("a")
    monkeypatch.setattr(store_module, "PING_AFTER_IDLE", 0)
    real, failed = store.engine.dialect.do_ping, []

    def ping(conn):
        if not failed:
            failed.append(conn)
            raise sqlite3.OperationalError("server closed the connection")
        return real(conn)

    monkeypatch.setattr(store.engine.dialect, "do_ping", ping)
    store.rate_limit("a")
    assert failed
    with store.tx(write=False) as db:
        assert db.scalar(text("SELECT SUM(count) FROM limits")) == 2


def test_spending_half_the_company_budget_still_raises_an_alert(tmp_path):
    store = Store(f"sqlite:///{tmp_path}/alert.sqlite3", free_enabled=True)
    store.activate_free("owner", "one")
    run = store.run(store.create_run("owner", "one", "codex", "first")["token"])

    def alerts():
        with store.tx(write=False) as db:
            return list(db.scalars(text("SELECT threshold FROM budget_alerts")))

    store.company_budget = 400_000
    first, _ = store.reserve(run, "below", 190_000)
    assert alerts() == []
    store.settle(first, 190_000, b"ok")
    store.reserve(run, "over", 20_000)
    assert alerts() == [50]
