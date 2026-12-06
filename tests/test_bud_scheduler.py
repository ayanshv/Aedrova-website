"""Scheduler: due monitors become Bud tasks in the worker, once per local date."""

import logging
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from aedrova_site.bud_tasks.activity import Activity
from aedrova_site.bud_tasks.authority import GONE, NOT_MEMBER, Authority
from aedrova_site.bud_tasks.monitors import MonitorStore
from aedrova_site.bud_tasks.scheduler import Scheduler
from aedrova_site.bud_tasks.store import TaskStore
from aedrova_site.store import Store

CREATED = datetime(2026, 12, 4, 12, tzinfo=UTC).timestamp()  # Friday 04:00 in Los Angeles
RUN = int(datetime(2026, 12, 4, 17, tzinfo=UTC).timestamp())  # 09:00 in Los Angeles
NEXT = int(datetime(2026, 12, 5, 17, tzinfo=UTC).timestamp())


class Clock:
    def __init__(self, now=CREATED):
        self.now = now

    def __call__(self):
        return self.now


class FakeFunctions:
    def __init__(self):
        self.roles, self.buds = {}, {}

    def bud_task_authority(self, workspace, user, dot):
        bud = self.buds.get(dot)
        if bud is not None and bud["workspace_id"] != workspace:
            bud = None
        return {"role": self.roles.get((workspace, user)), "bud": bud}


class World:
    def __init__(self, tmp_path):
        self.clock = Clock()
        self.store = Store(f"sqlite:///{tmp_path / 'sched.db'}", Fernet.generate_key().decode())
        self.monitors = MonitorStore(self.store, clock=self.clock)
        self.tasks = TaskStore(self.store, clock=self.clock)
        self.activity = Activity(self.store, clock=self.clock)
        self.functions = FakeFunctions()
        self.authority = Authority(self.store, functions=self.functions)
        self.workspace, self.owner, self.dot = str(uuid4()), str(uuid4()), str(uuid4())
        self.billing = str(uuid4())
        self.functions.roles[(self.workspace, self.owner)] = "member"
        self.functions.buds[self.dot] = {
            "id": self.dot,
            "workspace_id": self.workspace,
            "name": "Scout",
        }

    def scheduler(self):
        return Scheduler(self.monitors, self.tasks, self.authority, self.activity, clock=self.clock)

    def monitor(self, **overrides):
        values = dict(
            goals="Open pull requests and failing builds", local_time="09:00", owner=self.owner
        )
        values.update(overrides)
        self.functions.roles.setdefault((self.workspace, values["owner"]), "member")
        return self.monitors.create(
            self.workspace,
            self.dot,
            values["owner"],
            values["goals"],
            [{"provider": "github", "resource": "aedrova/site"}],
            values["local_time"],
            "America/Los_Angeles",
            "daily",
            billing_workspace=self.billing,
        )

    def monitor_tasks(self):
        return [
            t
            for t in self.tasks.listing(self.workspace, self.owner, limit=200, everyone=True)
            if t["origin"] == "monitor"
        ]


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def test_due_monitor_creates_one_task(world):
    monitor = world.monitor()
    assert monitor["next_run"] == RUN
    assert world.scheduler().tick(RUN - 60) == 0  # not due yet
    world.clock.now = RUN + 60
    assert world.scheduler().tick(RUN + 60) == 1
    (task,) = world.monitor_tasks()
    assert task["origin"] == "monitor" and task["reply_to"] is None
    assert task["request"] == "Daily update: Open pull requests and failing builds"
    assert task["title"] == "Scout daily update"
    assert task["billing_workspace"] == world.billing
    assert task["assigned_by"] == world.owner and task["dot"] == world.dot
    assert task["run_key"] == f"{monitor['id']}:2026-12-04"
    after = world.monitors.get(monitor["id"])
    assert after["next_run"] == NEXT
    assert after["last_task"] == task["id"]
    assert after["last_status"] == "created"
    assert after["last_local_date"] == "2026-12-04"
    assert world.scheduler().tick(RUN + 120) == 0  # the same day never runs twice
    assert len(world.monitor_tasks()) == 1


def test_two_workers_same_minute_one_task(world):
    monitor = world.monitor()
    first, second = world.scheduler(), world.scheduler()
    # Both read the due row before either advances it.
    due = world.monitors.due(RUN + 30)
    original_due = world.monitors.due
    world.monitors.due = lambda now, limit=20: [dict(m) for m in due]
    try:
        made = first.tick(RUN + 30) + second.tick(RUN + 30)
    finally:
        world.monitors.due = original_due
    assert made == 1
    (task,) = world.monitor_tasks()
    after = world.monitors.get(monitor["id"])
    assert after["next_run"] == NEXT
    assert after["last_task"] == task["id"]


def test_lost_claim_advancing_first_keeps_the_winners_record(world):
    """A claim with no task yet is finished by whoever sees it; the run key keeps one task."""
    monitor = world.monitor()
    world.monitors.claim_run(monitor["id"], "2026-12-04", RUN)  # another worker won the claim
    assert world.scheduler().tick(RUN + 30) == 1
    assert world.monitors.get(monitor["id"])["next_run"] == NEXT
    (made,) = world.monitor_tasks()
    # The claim's winner creating its task afterwards gets the same task back.
    task = world.tasks.create(
        world.workspace,
        world.dot,
        world.owner,
        "Daily update: x",
        title="Scout daily update",
        origin="monitor",
        billing_workspace=world.billing,
        run_key=f"{monitor['id']}:2026-12-04",
    )
    assert task["id"] == made["id"]
    world.monitors.record_run(monitor["id"], "2026-12-04", status="created", task_id=task["id"])
    after = world.monitors.get(monitor["id"])
    assert after["last_task"] == task["id"] and after["last_status"] == "created"
    assert len(world.monitor_tasks()) == 1


class Crash(BaseException):
    """The worker process dying: nothing after it runs, not even ``finally``."""


def claim_task(world, monitor_id, date):
    from sqlalchemy import text

    with world.store.tx(write=False) as db:
        return db.execute(
            text("SELECT task_id FROM bud_monitor_runs WHERE monitor_id=:m AND local_date=:d"),
            {"m": monitor_id, "d": date},
        ).one()[0]


def crash_after_claim(world, monkeypatch):
    """Tick once and die between claim_run and create_task, before the monitor advances."""
    monkeypatch.setattr(world.tasks, "create", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    monkeypatch.setattr(world.monitors, "advance", lambda *a, **k: (_ for _ in ()).throw(Crash()))
    with pytest.raises(Crash):
        world.scheduler().tick(RUN + 30)
    monkeypatch.undo()


def test_crash_after_claim_creates_the_task_on_the_next_tick(world, monkeypatch):
    monitor = world.monitor()
    crash_after_claim(world, monkeypatch)
    assert world.monitor_tasks() == []
    assert claim_task(world, monitor["id"], "2026-12-04") is None
    assert world.monitors.get(monitor["id"])["next_run"] == RUN  # still due

    assert world.scheduler().tick(RUN + 90) == 1

    (task,) = world.monitor_tasks()
    assert task["run_key"] == f"{monitor['id']}:2026-12-04"
    assert claim_task(world, monitor["id"], "2026-12-04") == task["id"]
    after = world.monitors.get(monitor["id"])
    assert after["next_run"] == NEXT and after["last_task"] == task["id"]
    assert world.scheduler().tick(RUN + 120) == 0
    assert len(world.monitor_tasks()) == 1


def test_recovering_a_claim_never_makes_a_second_task(world, monkeypatch):
    monitor = world.monitor()
    crash_after_claim(world, monkeypatch)
    # Two workers read the still-due monitor in the same minute and both find the open claim.
    due = world.monitors.due(RUN + 90)
    original_due = world.monitors.due
    world.monitors.due = lambda now, limit=20: [dict(m) for m in due]
    try:
        made = world.scheduler().tick(RUN + 90) + world.scheduler().tick(RUN + 90)
    finally:
        world.monitors.due = original_due
    assert made == 1
    (task,) = world.monitor_tasks()
    assert claim_task(world, monitor["id"], "2026-12-04") == task["id"]
    # A task that exists for the run key, but was never recorded on the claim, is not redone.
    world.monitors.claim_run(monitor["id"], "2026-12-05", NEXT)
    world.tasks.create(
        world.workspace,
        world.dot,
        world.owner,
        "Daily update: x",
        title="Scout daily update",
        origin="monitor",
        billing_workspace=world.billing,
        run_key=f"{monitor['id']}:2026-12-05",
    )
    assert world.scheduler().tick(NEXT + 30) == 0
    assert len(world.monitor_tasks()) == 2


def test_open_claim_past_the_window_is_skipped_not_run(world, monkeypatch):
    monitor = world.monitor()
    crash_after_claim(world, monkeypatch)
    late = RUN + 7 * 3600
    world.clock.now = late
    assert world.scheduler().tick(late) == 0
    assert world.monitor_tasks() == []
    after = world.monitors.get(monitor["id"])
    assert after["last_status"] == "skipped" and after["next_run"] == NEXT


def test_creator_left_workspace_pauses_with_reason(world):
    monitor = world.monitor()
    del world.functions.roles[(world.workspace, world.owner)]
    assert world.scheduler().tick(RUN + 60) == 0
    after = world.monitors.get(monitor["id"])
    assert after["paused_reason"] == NOT_MEMBER
    assert after["next_run"] == NEXT
    assert world.monitor_tasks() == []
    assert world.monitors.due(NEXT + 60) == []  # paused monitors are not due


def test_deleted_bud_pauses(world):
    monitor = world.monitor()
    del world.functions.buds[world.dot]
    assert world.scheduler().tick(RUN + 60) == 0
    assert world.monitors.get(monitor["id"])["paused_reason"] == GONE
    assert world.monitor_tasks() == []


def test_missed_over_window_skips_and_notes(world):
    monitor = world.monitor()
    late = RUN + 6 * 3600 + 60
    world.clock.now = late
    assert world.scheduler().tick(late) == 0
    assert world.scheduler().tick(late) == 0
    assert world.monitor_tasks() == []
    after = world.monitors.get(monitor["id"])
    assert after["last_status"] == "skipped"
    assert after["last_local_date"] == "2026-12-04"
    assert after["next_run"] == NEXT
    other = str(uuid4())
    notes = [
        row
        for row in world.activity.recent(world.workspace, other, limit=50)
        if row["kind"] == "monitor_update"
    ]
    assert len(notes) == 1
    assert notes[0]["summary"] == "Skipped 2026-12-04: the update was more than 6 hours late."
    assert notes[0]["visible_to"] == "workspace"


def test_exactly_six_hours_late_still_runs(world):
    world.monitor()
    assert world.scheduler().tick(RUN + 6 * 3600) == 1


def test_task_creation_is_idempotent_by_run_key(world):
    values = dict(title="Scout daily update", origin="monitor", billing_workspace=world.billing)
    first = world.tasks.create(
        world.workspace, world.dot, world.owner, "Daily update: a", run_key="m:2026-12-04", **values
    )
    again = world.tasks.create(
        world.workspace, world.dot, world.owner, "Daily update: b", run_key="m:2026-12-04", **values
    )
    assert again["id"] == first["id"] and again["request"] == "Daily update: a"
    plain = [
        world.tasks.create(world.workspace, world.dot, world.owner, "x", **values) for _ in range(2)
    ]
    assert plain[0]["id"] != plain[1]["id"] and plain[0]["run_key"] is None
    assert len(world.monitor_tasks()) == 3


def test_delete_monitor_cancels_waiting_task(world):
    monitor = world.monitor()
    other = world.monitor(goals="Something else", owner=str(uuid4()))  # a teammate's
    world.clock.now = RUN + 60
    assert world.scheduler().tick(RUN + 60) == 2
    keep = world.tasks.create(
        world.workspace,
        world.dot,
        world.owner,
        "Chat task",
        title="Chat",
        billing_workspace=world.billing,
    )
    world.monitors.delete(monitor["id"], world.owner)
    assert world.tasks.cancel_monitor_tasks(monitor["id"]) == 1
    assert world.tasks.cancel_monitor_tasks(monitor["id"]) == 0
    states = {t["run_key"]: t["state"] for t in world.monitor_tasks()}
    assert states[f"{monitor['id']}:2026-12-04"] == "cancelled"
    assert states[f"{other['id']}:2026-12-04"] == "assigned"
    assert world.tasks.get(keep["id"])["state"] == "assigned"


def test_error_creating_task_still_advances_and_continues(world, caplog):
    broken = world.monitor()
    healthy = world.monitor(goals="Releases", owner=str(uuid4()))  # a teammate's
    original = world.tasks.create
    calls = []

    def create(*args, **kwargs):
        calls.append(kwargs["run_key"])
        if kwargs["run_key"].startswith(broken["id"]):
            raise RuntimeError("secret detail")
        return original(*args, **kwargs)

    world.tasks.create = create
    with caplog.at_level(logging.WARNING):
        assert world.scheduler().tick(RUN + 60) == 1
    assert len(calls) == 2
    assert world.monitors.get(broken["id"])["next_run"] == NEXT
    assert world.monitors.get(broken["id"])["last_status"] == "failed"
    assert world.monitors.get(healthy["id"])["last_status"] == "created"
    assert "RuntimeError" in caplog.text and "secret detail" not in caplog.text


def test_credential_in_request_pauses_without_task(world, monkeypatch):
    from aedrova_site.bud_tasks import scheduler as scheduler_module

    monitor = world.monitor()
    monkeypatch.setattr(scheduler_module, "credential_rules", lambda data: ["token"])
    assert world.scheduler().tick(RUN + 60) == 0
    assert world.monitor_tasks() == []
    assert world.monitors.get(monitor["id"])["paused_reason"]
    assert world.monitors.get(monitor["id"])["next_run"] == NEXT
