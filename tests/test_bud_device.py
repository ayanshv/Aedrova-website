"""DeviceStore: heartbeats and the browser steps a person's desktop app claims and finishes."""

import threading
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text

from aedrova_site.bud_tasks.device import RESULT_LIMIT, TRUNCATED, DeviceStore
from aedrova_site.bud_tasks.store import TaskStore
from aedrova_site.store import Denied, Store

NOW = 1_796_400_000


class Clock:
    def __init__(self, now=NOW):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def devices(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'devices.db'}", Fernet.generate_key().decode())
    clock = Clock()
    task_store = TaskStore(store, clock=clock)
    device_store = DeviceStore(store, clock=clock)
    device_store.attach(task_store)
    device_store.clock_ref, device_store.tasks_ref = clock, task_store
    return device_store


def new_task(devices, user, **extra):
    workspace = extra.pop("workspace", None) or str(uuid4())
    return devices.tasks_ref.create(
        workspace,
        str(uuid4()),
        user,
        "Check the pricing page",
        title="Pricing check",
        billing_workspace=workspace,
        **extra,
    )


def enqueue(devices, user, action="open", args=None, *, task=None, key=None):
    task = task or new_task(devices, user)
    return devices.enqueue(
        task["id"],
        task["workspace"],
        user,
        action,
        {"url": "https://example.com/"} if args is None else args,
        key or str(uuid4()),
    )


def test_enqueue_validates_action_and_args(devices):
    user = str(uuid4())
    step = enqueue(devices, user)
    assert step["state"] == "pending" and step["action"] == "open"
    assert step["args"] == {"url": "https://example.com/"} and step["user_id"] == user
    for action, args in (
        ("open", {"url": "file:///etc/passwd"}),
        ("open", {"url": "javascript:alert(1)"}),
        ("open", {"url": "https://user:pw@example.com/"}),
        ("open", {"url": "https://example.com/" + "a" * 2000}),
        ("open", {"url": "https://"}),
        ("open", {"url": 5}),
        ("open", {}),
        ("open", {"url": "https://example.com/", "extra": 1}),
        ("download", {}),
        ("type", {"ref": "e1", "text": "x" * 501}),
        ("type", {"ref": "e1"}),
        ("click", {"ref": "r" * 201}),
        ("click", {"ref": ""}),
        ("scroll", {"direction": "left"}),
        ("wait", {"seconds": 0}),
        ("wait", {"seconds": 11}),
        ("wait", {"seconds": True}),
        ("wait", {"seconds": 2.5}),
        ("read", {"url": "https://example.com/"}),
        ("press", {}),
        ("back", ["not", "an", "object"]),
        ("open", {"url": " https://a.com"}),
        ("open", {"url": "https://a.com/x y"}),
        ("open", {"url": "https://a.com/\tx"}),
        ("open", {"url": "https://a.com:99999/"}),
        ("open", {"url": "https://a.com:0x50/"}),
        ("open", {"url": "https://good.com\\.evil.com/"}),
        ("open", {"url": "https://a.com/\\path"}),
        ("open", {"url": "https://" + "a" * 64 + ".com/"}),
    ):
        with pytest.raises(ValueError):
            enqueue(devices, user, action, args)
    secret = "ghp_" + "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8"
    with pytest.raises(Denied):
        enqueue(devices, user, "type", {"ref": "e1", "text": "token " + secret})
    for action, args in (
        ("read", {}),
        ("screenshot", {}),
        ("scroll", {"direction": "down"}),
        ("back", {}),
        ("wait", {"seconds": 10}),
        ("click", {"ref": "e12"}),
        ("type", {"ref": "e3", "text": "hello"}),
        ("press", {"text": "Enter"}),
        ("open", {"url": "http://example.com/a?b=c"}),
        ("open", {"url": "https://example.com:8443/"}),
        ("open", {"url": "https://bücher.de/"}),
    ):
        assert enqueue(devices, user, action, args)["args"] == args


def test_enqueue_same_key_returns_existing_step(devices):
    user = str(uuid4())
    task = new_task(devices, user)
    first = enqueue(devices, user, task=task, key="call-1")
    again = enqueue(devices, user, "read", {}, task=task, key="call-1")
    assert again["id"] == first["id"] and again["action"] == "open"
    other = enqueue(devices, user, "read", {}, task=task, key="call-2")
    assert other["id"] != first["id"] and other["seq"] == first["seq"] + 1
    assert [s["id"] for s in devices.pending_for_task(task["id"])] == [first["id"], other["id"]]


def test_claim_is_exclusive_and_per_user(devices):
    owner, other = str(uuid4()), str(uuid4())
    first = enqueue(devices, owner)
    devices.clock_ref.now += 1
    second = enqueue(devices, owner, "read", {})
    assert devices.claim(other, "device-other") is None
    claimed = devices.claim(owner, "device-aaa")
    assert claimed["id"] == first["id"] and claimed["state"] == "claimed"
    assert claimed["claimed_by"] == "device-aaa"
    assert claimed["claimed_until"] == NOW + 1 + 120
    assert devices.claim(owner, "device-bbb")["id"] == second["id"]
    assert devices.claim(owner, "device-bbb") is None


def test_claim_is_atomic_across_threads(devices):
    owner = str(uuid4())
    enqueue(devices, owner)
    results, barrier = [], threading.Barrier(4)

    def grab(name):
        barrier.wait()
        results.append(devices.claim(owner, name))

    threads = [threading.Thread(target=grab, args=(f"device-{i:04d}",)) for i in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len([r for r in results if r is not None]) == 1


def test_expired_claim_can_be_reclaimed(devices):
    owner = str(uuid4())
    step = enqueue(devices, owner)
    devices.claim(owner, "device-aaa", lease=30)
    devices.clock_ref.now += 30
    assert devices.claim(owner, "device-bbb") is None  # lease still holds at its last second
    devices.clock_ref.now += 1
    taken = devices.claim(owner, "device-bbb")
    assert taken["id"] == step["id"] and taken["claimed_by"] == "device-bbb"
    with pytest.raises(Denied):
        devices.finish(step["id"], owner, "device-aaa", "late", True)


def test_finish_is_idempotent_and_claimer_only(devices):
    owner, other = str(uuid4()), str(uuid4())
    step = enqueue(devices, owner)
    with pytest.raises(Denied):  # not claimed yet
        devices.finish(step["id"], owner, "device-aaa", "x", True)
    devices.claim(owner, "device-aaa")
    with pytest.raises(LookupError):  # another person's step looks missing
        devices.finish(step["id"], other, "device-aaa", "x", True)
    with pytest.raises(Denied):
        devices.finish(step["id"], owner, "device-bbb", "x", True)
    done = devices.finish(step["id"], owner, "device-aaa", "Example Domain", True)
    assert done["state"] == "done" and done["result"] == "Example Domain"
    again = devices.finish(step["id"], owner, "device-aaa", "changed", False)
    assert again["state"] == "done" and again["result"] == "Example Domain"
    with pytest.raises(Denied):
        devices.finish(step["id"], owner, "device-bbb", "changed", False)
    assert devices.get(step["id"])["result"] == "Example Domain"
    assert devices.pending_for_task(step["task"]) == []

    failed = enqueue(devices, owner)
    devices.claim(owner, "device-aaa")
    long = "y" * (RESULT_LIMIT + 50)
    stored = devices.finish(failed["id"], owner, "device-aaa", long, False)
    assert stored["state"] == "failed"
    assert len(stored["result"]) == RESULT_LIMIT and stored["result"].endswith(TRUNCATED)
    with pytest.raises(LookupError):
        devices.get(str(uuid4()))


def test_finish_after_lease_is_refused(devices):
    owner = str(uuid4())
    step = enqueue(devices, owner)
    devices.claim(owner, "device-aaa", lease=10)
    devices.clock_ref.now += 11
    with pytest.raises(Denied):
        devices.finish(step["id"], owner, "device-aaa", "late", True)
    assert devices.get(step["id"])["state"] == "claimed"


def test_expire_marks_old_steps(devices):
    owner = str(uuid4())
    clock = devices.clock_ref
    old_claimed = enqueue(devices, owner)
    clock.now += 1
    old_done = enqueue(devices, owner)
    clock.now += 1
    old_pending = enqueue(devices, owner)
    assert devices.claim(owner, "device-aaa")["id"] == old_claimed["id"]
    assert devices.claim(owner, "device-aaa")["id"] == old_done["id"]
    devices.finish(old_done["id"], owner, "device-aaa", "ok", True)
    clock.now += 298
    fresh = enqueue(devices, owner)
    devices.clock_ref.now += 310  # old steps are now over 10 minutes old
    assert devices.expire(devices.clock_ref.now) == 2
    assert devices.get(old_pending["id"])["state"] == "expired"
    assert devices.get(old_claimed["id"])["state"] == "expired"
    assert devices.get(old_done["id"])["state"] == "done"
    assert devices.get(fresh["id"])["state"] == "pending"
    assert devices.expire(devices.clock_ref.now) == 0


def test_claim_skips_steps_older_than_ten_minutes(devices):
    owner = str(uuid4())
    enqueue(devices, owner)
    devices.clock_ref.now += 601
    assert devices.claim(owner, "device-aaa") is None


def test_online_window(devices):
    owner, other = str(uuid4()), str(uuid4())
    assert devices.online(owner) is False
    devices.beat(owner, "device-aaa")
    assert devices.online(owner) is True and devices.online(other) is False
    devices.clock_ref.now += 90
    assert devices.online(owner) is True
    devices.clock_ref.now += 1
    assert devices.online(owner) is False
    assert devices.online(owner, within=200) is True
    devices.beat(owner, "device-aaa")
    assert devices.online(owner) is True
    for bad in ("short", "x" * 65, "has space1", "semi;colon", 12345678):
        with pytest.raises(ValueError):
            devices.beat(owner, bad)


def test_online_matches_the_workspace_the_app_has_open(devices):
    owner = str(uuid4())
    here, there = str(uuid4()), str(uuid4())
    devices.beat(owner, "device-aaa", workspace=here)
    assert devices.online(owner, here) is True
    assert devices.online(owner, there) is False
    devices.beat(owner, "device-aaa", workspace=there)  # the app switched workspace
    assert devices.online(owner, here) is False and devices.online(owner, there) is True
    devices.beat(owner, "device-bbb")  # a device that does not say which workspace
    assert devices.online(owner, here) is True


def test_enqueue_requires_the_task_assigner(devices):
    owner, other = str(uuid4()), str(uuid4())
    task = new_task(devices, owner)
    args = {"url": "https://example.com/"}
    with pytest.raises(Denied):
        devices.enqueue(task["id"], task["workspace"], other, "open", args, "k1")
    with pytest.raises(Denied):
        devices.enqueue(task["id"], str(uuid4()), owner, "open", args, "k2")
    with pytest.raises(LookupError):
        devices.enqueue(str(uuid4()), task["workspace"], owner, "open", args, "k3")
    part = new_task(devices, owner, workspace=task["workspace"], parent_id=task["id"])
    step = devices.enqueue(part["id"], part["workspace"], owner, "open", args, "k4")
    assert step["user_id"] == owner
    # A part whose stored assigner differs from its parent's is refused for both.
    odd = new_task(devices, other, workspace=task["workspace"], parent_id=task["id"])
    for user in (owner, other):
        with pytest.raises(Denied):
            devices.enqueue(odd["id"], odd["workspace"], user, "open", args, "k5")


def test_claim_skips_steps_of_ended_tasks(devices):
    owner = str(uuid4())
    tasks = devices.tasks_ref
    cancelled = enqueue(devices, owner)
    tasks.cancel(cancelled["task"], owner)
    completed = enqueue(devices, owner)
    tasks.transition(completed["task"], "planning")
    tasks.transition(completed["task"], "completed", result={"summary": "done"})
    assert devices.get(cancelled["id"])["state"] == "expired"
    assert devices.get(completed["id"])["state"] == "expired"
    assert devices.claim(owner, "device-aaa") is None

    # Even without the hook, a step of a task that ended is never handed out.
    failed = enqueue(devices, owner)
    with devices.store.tx() as db:
        db.execute(text("UPDATE bud_tasks SET state='failed' WHERE id=:id"), {"id": failed["task"]})
    assert devices.claim(owner, "device-aaa") is None
    assert devices.get(failed["id"])["state"] == "pending"
    devices.end_task(failed["task"])
    assert devices.get(failed["id"])["state"] == "expired"


def test_lease_never_outlives_the_step(devices):
    owner = str(uuid4())
    step = enqueue(devices, owner)
    devices.clock_ref.now = NOW + 570  # minute 9.5
    claimed = devices.claim(owner, "device-aaa")
    assert claimed["claimed_until"] == NOW + 600
    devices.clock_ref.now = NOW + 600
    assert devices.finish(step["id"], owner, "device-aaa", "ok", True)["state"] == "done"

    late = enqueue(devices, owner)
    devices.clock_ref.now += 591  # under 10 seconds left
    assert devices.claim(owner, "device-aaa") is None
    assert devices.get(late["id"])["state"] == "pending"


@pytest.mark.parametrize(
    ("action", "args"),
    [("click", {"ref": "3"}), ("press", {"text": "Enter"}), ("type", {"ref": "2", "text": "x"})],
)
def test_unconfirmed_interaction_is_not_replayed(devices, action, args):
    owner = str(uuid4())
    step = enqueue(devices, owner, action, args)
    assert devices.claim(owner, "device-aaa", lease=30)["id"] == step["id"]
    devices.clock_ref.now += 31
    assert devices.claim(owner, "device-bbb") is None
    assert devices.claim(owner, "device-aaa") is None
    devices.expire()
    failed = devices.get(step["id"])
    assert failed["state"] == "failed" and "check" in failed["result"].lower()


def test_an_older_devices_table_gains_the_workspace_column(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'old.db'}", Fernet.generate_key().decode())
    with store.tx() as db:
        db.execute(
            text(
                "CREATE TABLE bud_devices (user_id TEXT NOT NULL, device_id TEXT NOT NULL, "
                "last_seen BIGINT NOT NULL, PRIMARY KEY (user_id, device_id))"
            )
        )
        db.execute(text("INSERT INTO bud_devices VALUES ('u1', 'device-old', :now)"), {"now": NOW})
    devices = DeviceStore(store, clock=Clock())
    assert devices.online("u1", str(uuid4())) is True  # an unscoped device counts anywhere
    devices.beat("u1", "device-old", workspace="w1")
    assert devices.online("u1", "w1") is True and devices.online("u1", "w2") is False
    DeviceStore(store, clock=Clock())  # creating it again leaves the column alone
