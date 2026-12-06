import threading
from datetime import UTC, datetime
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text

from aedrova_site.bud_tasks import schedule
from aedrova_site.bud_tasks.monitors import MonitorExists, MonitorStore
from aedrova_site.store import Denied, Store

UTC = UTC
NOW = datetime(2026, 12, 4, 12, tzinfo=UTC).timestamp()  # Friday 04:00 in Los Angeles


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def monitors(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'monitors.db'}", Fernet.generate_key().decode())
    clock = Clock()
    monitor_store = MonitorStore(store, clock=clock)
    monitor_store.clock_ref = clock
    return monitor_store


def epoch(*parts):
    return int(datetime(*parts, tzinfo=UTC).timestamp())


def new_monitor(monitors, owner=None, workspace=None, dot=None, **overrides):
    workspace = workspace or str(uuid4())
    values = dict(
        goals="Open pull requests and failing builds",
        sources=[{"provider": "github", "resource": "aedrova/site"}],
        local_time="09:00",
        tz="America/Los_Angeles",
        days="daily",
    )
    values.update(overrides)
    return monitors.create(
        workspace,
        dot or str(uuid4()),
        owner or str(uuid4()),
        values.pop("goals"),
        values.pop("sources"),
        values.pop("local_time"),
        values.pop("tz"),
        values.pop("days"),
        billing_workspace=workspace,
    )


def test_create_stores_schedule_and_lists_for_owner(monitors):
    workspace, owner, other = str(uuid4()), str(uuid4()), str(uuid4())
    monitor = new_monitor(monitors, owner=owner, workspace=workspace)
    assert monitor["enabled"] is True
    assert monitor["paused_reason"] is None
    assert monitor["billing_workspace"] == workspace
    assert monitor["sources"] == [{"provider": "github", "resource": "aedrova/site"}]
    assert monitor["next_run"] == epoch(2026, 12, 4, 17)  # 09:00 PST
    assert monitor["created"] == monitor["updated"] == int(NOW)
    assert monitors.get(monitor["id"]) == monitor
    new_monitor(monitors, owner=other, workspace=workspace)
    assert [m["id"] for m in monitors.listing(workspace, owner)] == [monitor["id"]]
    assert len(monitors.listing(workspace, owner, everyone=True)) == 2
    with pytest.raises(LookupError):
        monitors.get(str(uuid4()))


def test_changing_timezone_recomputes_next_run(monitors):
    owner = str(uuid4())
    monitor = new_monitor(monitors, owner=owner)
    changed = monitors.update(monitor["id"], owner, tz="Asia/Kolkata")
    assert changed["tz"] == "Asia/Kolkata"
    assert changed["next_run"] == epoch(2026, 12, 5, 3, 30)  # 09:00 IST on the 5th
    changed = monitors.update(monitor["id"], owner, local_time="18:00", days="weekdays")
    assert changed["next_run"] == epoch(2026, 12, 4, 12, 30)  # 18:00 IST, Friday
    # Changing only the goals keeps the run that is already scheduled.
    kept = monitors.update(monitor["id"], owner, goals="Just the failing builds")
    assert kept["next_run"] == changed["next_run"]
    assert kept["goals"] == "Just the failing builds"
    with pytest.raises(ValueError):
        monitors.update(monitor["id"], owner, tz="Mars/Olympus")
    with pytest.raises(ValueError):
        monitors.update(monitor["id"], owner, owner_id="someone")
    assert monitors.get(monitor["id"])["tz"] == "Asia/Kolkata"


def test_create_validates_fields(monitors):
    with pytest.raises(ValueError):
        new_monitor(monitors, goals="   ")
    with pytest.raises(ValueError):
        new_monitor(monitors, goals="x" * 501)
    new_monitor(monitors, goals="x" * 500)
    with pytest.raises(ValueError):
        new_monitor(monitors, local_time="25:00")
    with pytest.raises(ValueError):
        new_monitor(monitors, tz="Mars/Olympus")
    with pytest.raises(ValueError):
        new_monitor(monitors, days="sometimes")
    source = {"provider": "github", "resource": "a/b"}
    for sources in (
        "github",
        [source] * 2,  # duplicate
        [{"provider": "github", "resource": f"a/{n}"} for n in range(9)],
        [{"provider": "github"}],
        [{"provider": "github", "resource": "a/b", "token": "x"}],
        [{"provider": "", "resource": "a/b"}],
        [{"provider": "github", "resource": 7}],
        [{"provider": "github", "resource": "r" * 201}],
        ["github"],
    ):
        with pytest.raises(ValueError):
            new_monitor(monitors, sources=sources)
    assert new_monitor(monitors, sources=[])["sources"] == []
    eight = [{"provider": "github", "resource": f"a/{n}"} for n in range(8)]
    assert new_monitor(monitors, sources=eight)["sources"] == eight


def test_goals_reject_credentials(monitors):
    secret = "ghp_" + "a" * 36
    with pytest.raises(Denied):
        new_monitor(monitors, goals=f"Check the repo with {secret}")
    with pytest.raises(Denied):
        new_monitor(monitors, sources=[{"provider": "github", "resource": secret}])
    owner = str(uuid4())
    monitor = new_monitor(monitors, owner=owner)
    with pytest.raises(Denied):
        monitors.update(monitor["id"], owner, goals=f"Use {secret}")
    assert monitors.get(monitor["id"])["goals"] == "Open pull requests and failing builds"


def test_only_owner_or_admin_can_change(monitors):
    owner, stranger, admin = str(uuid4()), str(uuid4()), str(uuid4())
    monitor = new_monitor(monitors, owner=owner)
    with pytest.raises(Denied):
        monitors.update(monitor["id"], stranger, goals="Mine now")
    with pytest.raises(Denied):
        monitors.set_enabled(monitor["id"], stranger, False)
    with pytest.raises(Denied):
        monitors.delete(monitor["id"], stranger)
    assert monitors.get(monitor["id"])["goals"] == "Open pull requests and failing builds"
    # An admin can only stop someone else's daily update (or delete it), never change it.
    only = "Only the person who set this up can change it."
    for change in ({"goals": "Admin edit"}, {"enabled": True}, {"goals": "x", "enabled": False}):
        with pytest.raises(Denied) as refused:
            monitors.update(monitor["id"], admin, is_admin=True, **change)
        assert str(refused.value) == only
    assert monitors.get(monitor["id"])["goals"] == "Open pull requests and failing builds"
    assert monitors.update(monitor["id"], admin, is_admin=True, enabled=False)["enabled"] is False
    with pytest.raises(Denied):
        monitors.set_enabled(monitor["id"], admin, True, is_admin=True)
    assert monitors.set_enabled(monitor["id"], admin, False, is_admin=True)["enabled"] is False
    # An admin's own daily update is theirs to change.
    own = new_monitor(monitors, owner=admin)
    assert monitors.update(own["id"], admin, goals="Mine", is_admin=True)["goals"] == "Mine"
    assert monitors.set_enabled(monitor["id"], owner, True)["enabled"] is True
    deleted = monitors.delete(monitor["id"], admin, is_admin=True)
    assert deleted["id"] == monitor["id"]
    with pytest.raises(LookupError):
        monitors.get(monitor["id"])
    with pytest.raises(LookupError):
        monitors.delete(monitor["id"], owner)


def test_due_returns_only_enabled_unpaused_monitors(monitors):
    owner = str(uuid4())
    due = new_monitor(monitors, owner=owner)
    disabled = new_monitor(monitors, owner=owner)
    paused = new_monitor(monitors, owner=owner)
    later = new_monitor(monitors, owner=owner, local_time="10:00")
    monitors.set_enabled(disabled["id"], owner, False)
    monitors.pause(paused["id"], "The person who set this up left the workspace.")
    assert monitors.get(paused["id"])["paused_reason"] == (
        "The person who set this up left the workspace."
    )
    run_at = epoch(2026, 12, 4, 17)
    assert monitors.due(run_at - 1) == []
    assert [m["id"] for m in monitors.due(run_at)] == [due["id"]]
    assert {m["id"] for m in monitors.due(epoch(2026, 12, 4, 18))} == {due["id"], later["id"]}
    assert len(monitors.due(epoch(2026, 12, 4, 18), limit=1)) == 1
    # Turning a paused monitor back on clears the reason and schedules from now.
    monitors.clock_ref.now = epoch(2026, 12, 4, 20)
    resumed = monitors.set_enabled(paused["id"], owner, True)
    assert resumed["paused_reason"] is None
    assert resumed["next_run"] == epoch(2026, 12, 5, 17)


def test_advance_moves_past_the_claimed_run_and_records_status(monitors):
    monitor = new_monitor(monitors)
    scheduled = monitor["next_run"]
    task_id = str(uuid4())
    advanced = monitors.advance(
        monitor["id"],
        scheduled + 60,
        expected=scheduled,
        status="started",
        local_date="2026-12-04",
        task_id=task_id,
    )
    assert advanced["next_run"] == epoch(2026, 12, 5, 17)
    assert advanced["last_status"] == "started"
    assert advanced["last_local_date"] == "2026-12-04"
    assert advanced["last_task"] == task_id
    # An ``after`` earlier than the run acted on still moves past it.
    again = monitors.advance(monitor["id"], 0, expected=advanced["next_run"])
    assert again["next_run"] == epoch(2026, 12, 6, 17)
    assert again["last_status"] == "started"
    with pytest.raises(LookupError):
        monitors.advance(str(uuid4()), scheduled, expected=scheduled)
    with pytest.raises(LookupError):
        monitors.pause(str(uuid4()), "Gone")


def test_advancing_twice_for_one_run_advances_once(monitors):
    monitor = new_monitor(monitors)
    scheduled = monitor["next_run"]
    first = monitors.advance(monitor["id"], scheduled + 60, expected=scheduled)
    # A second worker that acted on the same run (e.g. it lost the claim) changes nothing.
    second = monitors.advance(
        monitor["id"], scheduled + 60, expected=scheduled, status="skipped", task_id="x"
    )
    assert first["next_run"] == second["next_run"] == epoch(2026, 12, 5, 17)
    assert second["last_status"] is None
    assert second["last_task"] is None
    assert monitors.get(monitor["id"])["next_run"] == epoch(2026, 12, 5, 17)


def test_advance_with_stale_expected_is_a_no_op(monitors):
    owner = str(uuid4())
    monitor = new_monitor(monitors, owner=owner)
    # The owner changes the schedule after a worker read the monitor.
    changed = monitors.update(monitor["id"], owner, local_time="11:00")
    stale = monitors.advance(monitor["id"], changed["next_run"] + 60, expected=monitor["next_run"])
    assert stale["next_run"] == changed["next_run"] == epoch(2026, 12, 4, 19)
    assert stale == monitors.get(monitor["id"])


def test_lost_claim_path_can_advance_safely(monitors):
    monitor = new_monitor(monitors)
    scheduled = monitor["next_run"]
    # Worker A claims and advances; worker B saw the same due row, loses the claim, advances.
    assert monitors.claim_run(monitor["id"], "2026-12-04", scheduled) is True
    monitors.advance(monitor["id"], scheduled + 5, expected=scheduled, status="started")
    assert monitors.claim_run(monitor["id"], "2026-12-04", scheduled) is False
    after_b = monitors.advance(monitor["id"], scheduled + 9, expected=scheduled)
    assert after_b["next_run"] == epoch(2026, 12, 5, 17)
    assert after_b["last_status"] == "started"


def test_set_enabled_on_an_active_monitor_keeps_next_run(monitors):
    owner = str(uuid4())
    monitor = new_monitor(monitors, owner=owner)
    # 18:00 UTC is after today's 17:00 run, which is due but not yet handled.
    monitors.clock_ref.now = epoch(2026, 12, 4, 18)
    again = monitors.set_enabled(monitor["id"], owner, True)
    assert again["next_run"] == monitor["next_run"]
    assert [m["id"] for m in monitors.due(epoch(2026, 12, 4, 18))] == [monitor["id"]]


def test_claim_refused_for_inactive_monitors(monitors):
    owner = str(uuid4())
    disabled = new_monitor(monitors, owner=owner)
    paused = new_monitor(monitors, owner=owner)
    deleted = new_monitor(monitors, owner=owner)
    monitors.set_enabled(disabled["id"], owner, False)
    monitors.pause(paused["id"], "The Bud was deleted.")
    monitors.delete(deleted["id"], owner)
    for monitor in (disabled, paused, deleted):
        assert monitors.claim_run(monitor["id"], "2026-12-04", monitor["next_run"]) is False
    assert monitors.claim_run(str(uuid4()), "2026-12-04", disabled["next_run"]) is False
    with monitors.store.tx(write=False) as db:
        rows = db.execute(text("SELECT COUNT(*) FROM bud_monitor_runs")).scalar()
    assert rows == 0
    # Turned back on, it can be claimed again.
    monitors.set_enabled(paused["id"], owner, True)
    assert monitors.claim_run(paused["id"], "2026-12-05", paused["next_run"]) is True


def test_moving_the_time_later_today_does_not_rerun_today(monitors):
    owner = str(uuid4())
    monitor = new_monitor(monitors, owner=owner)
    assert monitors.claim_run(monitor["id"], "2026-12-04", monitor["next_run"]) is True
    monitors.clock_ref.now = epoch(2026, 12, 4, 18)  # 10:00 in Los Angeles, after today's run
    later = monitors.update(monitor["id"], owner, local_time="15:00")
    # Today already had its run, so the next one shown is tomorrow's, the one that will post.
    assert later["next_run"] == epoch(2026, 12, 5, 23)  # 15:00 PST on the 5th
    assert monitors.claim_run(monitor["id"], "2026-12-04", epoch(2026, 12, 4, 23)) is False


def test_changing_to_an_earlier_zone_after_todays_run_schedules_tomorrow(monitors):
    owner = str(uuid4())
    monitor = new_monitor(monitors, owner=owner)
    assert monitors.claim_run(monitor["id"], "2026-12-04", monitor["next_run"]) is True
    monitors.clock_ref.now = epoch(2026, 12, 4, 18)  # 08:00 in Honolulu: 09:00 is still ahead
    hawaii = monitors.update(monitor["id"], owner, tz="Pacific/Honolulu")
    assert hawaii["next_run"] == epoch(2026, 12, 5, 19)  # 09:00 HST on the 5th
    # A date with no run yet is still scheduled today.
    tokyo = monitors.update(monitor["id"], owner, tz="Asia/Tokyo")
    assert tokyo["next_run"] == epoch(2026, 12, 5, 0)  # 09:00 JST on the 5th, a new date there


def test_a_recorded_run_also_blocks_its_date(monitors):
    owner = str(uuid4())
    monitor = new_monitor(monitors, owner=owner)
    # The day ran (its claim row was removed with an older store), and its date was recorded.
    monitors.record_run(monitor["id"], "2026-12-04", status="created", task_id="t1")
    monitors.clock_ref.now = epoch(2026, 12, 4, 18)
    later = monitors.update(monitor["id"], owner, local_time="15:00")
    assert later["next_run"] == epoch(2026, 12, 5, 23)
    # A skipped day did not post, so it does not block anything.
    other = new_monitor(monitors, owner=owner)
    monitors.record_run(other["id"], "2026-12-04", status="skipped")
    moved = monitors.update(other["id"], owner, local_time="15:00")
    assert moved["next_run"] == epoch(2026, 12, 4, 23)


def test_turning_back_on_after_todays_run_schedules_tomorrow(monitors):
    owner = str(uuid4())
    monitor = new_monitor(monitors, owner=owner, local_time="15:00")
    assert monitors.claim_run(monitor["id"], "2026-12-04", monitor["next_run"]) is True
    monitors.set_enabled(monitor["id"], owner, False)
    monitors.clock_ref.now = epoch(2026, 12, 4, 18)
    monitors.update(monitor["id"], owner, tz="America/Denver")  # off: no run is scheduled
    back = monitors.set_enabled(monitor["id"], owner, True)
    assert back["next_run"] == epoch(2026, 12, 5, 22)  # 15:00 MST on the 5th, not today
    again = monitors.update(monitor["id"], owner, enabled=False)
    assert again["enabled"] is False
    on = monitors.update(monitor["id"], owner, enabled=True)
    assert on["next_run"] == epoch(2026, 12, 5, 22)


def test_claim_run_is_exclusive_per_local_date(monitors):
    monitor = new_monitor(monitors)
    other = new_monitor(monitors)
    scheduled = monitor["next_run"]
    assert monitors.claim_run(monitor["id"], "2026-12-04", scheduled) is True
    assert monitors.claim_run(monitor["id"], "2026-12-04", scheduled) is False
    assert monitors.claim_run(monitor["id"], "2026-12-04", scheduled + 3600) is False
    assert monitors.claim_run(monitor["id"], "2026-12-05", scheduled + 86400) is True
    assert monitors.claim_run(other["id"], "2026-12-04", scheduled) is True


def test_claim_run_races_have_one_winner(monitors):
    monitor = new_monitor(monitors)
    results, barrier = [], threading.Barrier(6)

    def claim():
        barrier.wait()
        results.append(monitors.claim_run(monitor["id"], "2026-12-04", monitor["next_run"]))

    threads = [threading.Thread(target=claim) for _ in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(results) == [False] * 5 + [True]


def test_delete_removes_its_runs(monitors):
    owner = str(uuid4())
    monitor = new_monitor(monitors, owner=owner)
    assert monitors.claim_run(monitor["id"], "2026-12-04", monitor["next_run"])
    monitors.delete(monitor["id"], owner)
    with monitors.store.tx(write=False) as db:
        left = db.execute(
            text("SELECT COUNT(*) FROM bud_monitor_runs WHERE monitor_id=:m"), {"m": monitor["id"]}
        ).scalar()
    assert left == 0


def test_one_monitor_per_bud_and_person(monitors):
    workspace, dot, owner = str(uuid4()), str(uuid4()), str(uuid4())
    first = new_monitor(monitors, owner=owner, workspace=workspace, dot=dot)
    with pytest.raises(MonitorExists) as raised:
        new_monitor(monitors, owner=owner, workspace=workspace, dot=dot)
    assert raised.value.id == first["id"]
    assert new_monitor(monitors, workspace=workspace, dot=dot)["id"] != first["id"]
    assert len(monitors.listing(workspace, owner, everyone=True)) == 2


def test_concurrent_creates_have_one_winner(monitors):
    workspace, dot, owner = str(uuid4()), str(uuid4()), str(uuid4())
    barrier, made, refused = threading.Barrier(2), [], []

    def create():
        barrier.wait()
        try:
            made.append(new_monitor(monitors, owner=owner, workspace=workspace, dot=dot)["id"])
        except MonitorExists as error:
            refused.append(error.id)

    threads = [threading.Thread(target=create) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(made) == 1 and refused == made


def unique_index(store):
    with store.tx(write=False) as db:
        rows = db.execute(text("PRAGMA index_list(bud_monitors)")).mappings().all()
    return any(row["name"] == "bud_monitors_one" for row in rows)


def test_existing_duplicates_skip_the_unique_index_with_a_warning(monitors, caplog):
    store = monitors.store
    assert unique_index(store)
    first = new_monitor(monitors)
    with store.tx() as db:
        db.execute(text("DROP INDEX bud_monitors_one"))
        db.execute(
            text(
                "INSERT INTO bud_monitors SELECT :id, workspace, dot, owner, goals, sources, "
                "days, local_time, tz, enabled, next_run, last_local_date, last_task, "
                "last_status, paused_reason, billing_workspace, created, updated "
                "FROM bud_monitors WHERE id=:first"
            ),
            {"id": str(uuid4()), "first": first["id"]},
        )
    with caplog.at_level("WARNING"):
        MonitorStore(store, clock=monitors.clock)  # startup does not fail
    assert not unique_index(store)
    assert "duplicate" in caplog.text and first["goals"] not in caplog.text
    assert len(monitors.listing(first["workspace"], first["owner"])) == 2  # nothing deleted

    monitors.delete(first["id"], first["owner"])
    MonitorStore(store, clock=monitors.clock)
    assert unique_index(store)


def test_fields_and_enabled_change_in_one_transaction(monitors, monkeypatch):
    monitor = new_monitor(monitors)
    owner = monitor["owner"]
    monitors.set_enabled(monitor["id"], owner, False)

    def broken(*_args):
        raise ValueError("No scheduled run in the next two weeks.")

    monkeypatch.setattr(schedule, "next_run", broken)
    with pytest.raises(ValueError):
        monitors.update(monitor["id"], owner, goals="Only failing builds", enabled=True)
    kept = monitors.get(monitor["id"])
    assert kept["goals"] == monitor["goals"] and kept["enabled"] is False
    monkeypatch.undo()

    monitors.pause(monitor["id"], "The Bud was removed.")
    monitors.clock_ref.now = NOW + 3600
    back = monitors.update(monitor["id"], owner, goals="Only failing builds", enabled=True)
    assert back["goals"] == "Only failing builds" and back["enabled"] is True
    assert back["paused_reason"] is None
    assert back["next_run"] == epoch(2026, 12, 4, 17)
    off = monitors.update(monitor["id"], owner, enabled=False, tz="UTC")
    assert off["enabled"] is False and off["tz"] == "UTC"
