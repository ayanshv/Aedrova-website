"""Bud worker: leases one task at a time, renews while it runs, stops cleanly on SIGTERM."""

import logging
import re
import signal
import threading
import time
from pathlib import Path

import pytest

from aedrova_site import bud_worker
from aedrova_site.bud_tasks.store import LeaseLost

ROOT = Path(__file__).resolve().parents[1]
WORKER = "host:1:abcd1234"


@pytest.fixture(autouse=True)
def restore_signals():
    saved = {number: signal.getsignal(number) for number in (signal.SIGTERM, signal.SIGINT)}
    yield
    for number, handler in saved.items():
        signal.signal(number, handler)


class FakeTasks:
    def __init__(self, *tasks):
        self.queue = list(tasks)
        self.leased, self.renewed, self.released = [], [], []
        self.lose_after = None
        self.order = []

    def wake_parents(self):
        self.order.append("wake")
        return 0

    def wake_device_tasks(self, devices):
        self.order.append(("wake_device", devices))
        return 0

    def lease(self, worker_id, seconds=120):
        self.order.append("lease")
        self.leased.append((worker_id, seconds))
        return self.queue.pop(0) if self.queue else None

    def renew(self, task_id, worker_id, seconds=120):
        self.renewed.append((task_id, worker_id, seconds))
        if self.lose_after is not None and len(self.renewed) >= self.lose_after:
            raise LeaseLost("lost")

    def release(self, task_id, worker_id):
        self.released.append((task_id, worker_id))


class Deps:
    def __init__(self, tasks, scheduler=None, devices=None):
        self.tasks = tasks
        self.scheduler = scheduler
        self.devices = devices


class FakeScheduler:
    def __init__(self, tasks, error=None):
        self.tasks, self.error, self.ticks = tasks, error, []

    def tick(self, now):
        self.tasks.order.append("tick")
        self.ticks.append(now)
        if self.error is not None:
            raise self.error
        return 0


def task(task_id="t1"):
    return {"id": task_id, "request": "secret plan for launch", "state": "assigned"}


def test_run_once_processes_one_task(monkeypatch, caplog):
    tasks = FakeTasks(task("t1"), task("t2"))
    seen = []

    def run(row, deps, worker_id):
        seen.append((row["id"], worker_id))
        return "completed"

    monkeypatch.setattr(bud_worker, "run_task", run)
    with caplog.at_level(logging.INFO, logger=bud_worker.LOG.name):
        assert bud_worker.run_once(Deps(tasks), WORKER) is True
    assert seen == [("t1", WORKER)]
    assert tasks.leased == [(WORKER, bud_worker.LEASE_SECONDS)]
    assert tasks.released == [("t1", WORKER)]
    assert len(tasks.queue) == 1
    lines = [record.getMessage() for record in caplog.records]
    assert any("t1" in line and "completed" in line for line in lines)
    assert not any("secret plan" in line for line in lines)


def test_run_once_wakes_parents_before_leasing(monkeypatch):
    tasks = FakeTasks(task("t1"))
    monkeypatch.setattr(bud_worker, "run_task", lambda *a: "completed")
    assert bud_worker.run_once(Deps(tasks), WORKER) is True
    assert tasks.order == ["wake", "lease"]
    assert bud_worker.run_once(Deps(tasks), WORKER) is False  # idle still wakes first
    assert tasks.order == ["wake", "lease", "wake", "lease"]


def test_run_once_wakes_device_tasks_before_leasing(monkeypatch):
    tasks = FakeTasks(task("t1"))
    devices = object()
    monkeypatch.setattr(bud_worker, "run_task", lambda *a: "completed")
    assert bud_worker.run_once(Deps(tasks, devices=devices), WORKER) is True
    assert tasks.order == ["wake", ("wake_device", devices), "lease"]
    assert bud_worker.run_once(Deps(tasks, devices=devices), WORKER) is False
    assert tasks.order[3:] == ["wake", ("wake_device", devices), "lease"]


def test_run_once_ticks_scheduler_before_leasing(monkeypatch):
    tasks = FakeTasks(task("t1"))
    scheduler = FakeScheduler(tasks)
    monkeypatch.setattr(bud_worker, "run_task", lambda *a: "completed")
    monkeypatch.setattr(bud_worker.time, "time", lambda: 1_800_000_000.5)
    assert bud_worker.run_once(Deps(tasks, scheduler), WORKER) is True
    assert tasks.order == ["wake", "tick", "lease"]
    assert scheduler.ticks == [1_800_000_000.5]
    assert bud_worker.run_once(Deps(tasks), WORKER) is False  # no scheduler: no tick
    assert tasks.order == ["wake", "tick", "lease", "wake", "lease"]


def test_scheduler_error_is_logged_by_type_and_leasing_continues(monkeypatch, caplog):
    tasks = FakeTasks(task("t1"))
    scheduler = FakeScheduler(tasks, error=RuntimeError("secret goals text"))
    monkeypatch.setattr(bud_worker, "run_task", lambda *a: "completed")
    with caplog.at_level(logging.INFO, logger=bud_worker.LOG.name):
        assert bud_worker.run_once(Deps(tasks, scheduler), WORKER) is True
    assert tasks.order == ["wake", "tick", "lease"]
    assert tasks.released == [("t1", WORKER)]
    assert "RuntimeError" in caplog.text and "secret goals" not in caplog.text


def test_idle_returns_false(monkeypatch):
    tasks = FakeTasks()
    monkeypatch.setattr(bud_worker, "run_task", lambda *a: (_ for _ in ()).throw(AssertionError))
    assert bud_worker.run_once(Deps(tasks), WORKER) is False
    assert tasks.released == []


def test_lease_is_renewed_while_the_task_runs_and_stops_after_loss(monkeypatch):
    tasks = FakeTasks(task("t1"))
    tasks.lose_after = 2
    started = threading.Event()

    def run(row, deps, worker_id):
        started.set()
        deadline = threading.Event()
        give_up = time.monotonic() + 2
        while len(tasks.renewed) < 2 and time.monotonic() < give_up:
            deadline.wait(0.005)
        deadline.wait(0.05)  # after the loss, renewing must stop
        return "lease_lost"

    monkeypatch.setattr(bud_worker, "run_task", run)
    assert bud_worker.run_once(Deps(tasks), WORKER, renew_every=0.01) is True
    assert started.is_set()
    assert len(tasks.renewed) == 2
    assert tasks.renewed[0] == ("t1", WORKER, bud_worker.LEASE_SECONDS)
    assert tasks.released == [("t1", WORKER)]


class RecordingStop:
    def __init__(self, stop_after):
        self.waits, self.stop_after = [], stop_after

    def is_set(self):
        return len(self.waits) >= self.stop_after

    def wait(self, seconds):
        self.waits.append(seconds)


def test_unexpected_error_releases_and_keeps_the_worker_alive(monkeypatch, caplog):
    tasks = FakeTasks(task("t1"), task("t2"))
    ran = []

    def run(row, deps, worker_id):
        ran.append(row["id"])
        raise RuntimeError("secret plan for launch")

    monkeypatch.setattr(bud_worker, "run_task", run)
    stop = RecordingStop(stop_after=1)
    with caplog.at_level(logging.INFO, logger=bud_worker.LOG.name):
        bud_worker.serve(Deps(tasks), WORKER, stop, idle=7)
    assert ran == ["t1"]  # the worker waited after the crash instead of leasing again at once
    assert stop.waits == [7]
    assert tasks.released == [("t1", WORKER)]
    assert not any("secret plan" in record.getMessage() for record in caplog.records)
    assert all(record.exc_info is None for record in caplog.records)


def test_sigterm_flag_stops_after_current_task(monkeypatch):
    tasks = FakeTasks(task("t1"), task("t2"))
    stop = threading.Event()
    ran = []

    def run(row, deps, worker_id):
        signal.raise_signal(signal.SIGTERM)  # arrives mid-task
        ran.append(row["id"])
        return "completed"

    monkeypatch.setattr(bud_worker, "run_task", run)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        bud_worker.install_signals(stop)
        bud_worker.serve(Deps(tasks), WORKER, stop)
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert ran == ["t1"]
    assert tasks.released == [("t1", WORKER)]
    assert [row["id"] for row in tasks.queue] == ["t2"]


def test_idle_sleep_is_interrupted_by_the_flag(monkeypatch):
    tasks = FakeTasks()
    stop = threading.Event()
    threading.Timer(0.05, stop.set).start()
    finished = threading.Event()

    def go():
        bud_worker.serve(Deps(tasks), WORKER, stop, idle=30)
        finished.set()

    thread = threading.Thread(target=go)
    thread.start()
    thread.join(2)
    assert finished.is_set()


def test_main_idles_until_sigterm_when_tasks_are_off(monkeypatch, caplog):
    """Render restarts a worker that exits, so with the flag off it waits for SIGTERM."""
    import os

    monkeypatch.delenv("AEDROVA_BUD_TASKS_ENABLED", raising=False)

    def build(config):
        raise AssertionError("no dependencies are built while tasks are off")

    returned = threading.Event()
    timer = threading.Timer(0.3, lambda: os.kill(os.getpid(), signal.SIGTERM))
    previous = {n: signal.getsignal(n) for n in (signal.SIGTERM, signal.SIGINT)}
    try:
        timer.start()
        with caplog.at_level(logging.INFO, logger=bud_worker.LOG.name):
            code = bud_worker.main(build=build)
        returned.set()
    finally:
        timer.cancel()
        for number, handler in previous.items():
            signal.signal(number, handler)
    assert code == 0 and returned.is_set()
    assert not timer.is_alive() and timer.finished.is_set()
    assert len([r for r in caplog.records if r.name == bud_worker.LOG.name]) == 1


def test_main_runs_until_stopped_and_closes(monkeypatch):
    closed = []
    tasks = FakeTasks(task("t1"))

    class Config:
        bud_tasks_enabled = True

    monkeypatch.setattr(bud_worker.Config, "load", classmethod(lambda cls: Config()))

    def run(row, deps, worker_id):
        signal.raise_signal(signal.SIGTERM)
        return "completed"

    monkeypatch.setattr(bud_worker, "run_task", run)
    previous = signal.getsignal(signal.SIGTERM)
    try:
        code = bud_worker.main(build=lambda config: (Deps(tasks), lambda: closed.append(True)))
    finally:
        signal.signal(signal.SIGTERM, previous)
    assert code == 0
    assert closed == [True]
    worker_id = tasks.leased[0][0]
    assert re.fullmatch(r"[^:]+:\d+:[0-9a-f]{8}", worker_id)


def _services(text):
    services = {}
    for block in re.split(r"\n  - type: ", "\n" + text.split("services:", 1)[1])[1:]:
        kind = block.split("\n", 1)[0].strip()
        name = re.search(r"^    name: (\S+)$", block, re.M).group(1)
        env = {}
        for key, rest in re.findall(r"^      - key: (\S+)\n((?:        .*\n?)*)", block, re.M):
            env[key] = rest.strip()
        services[name] = {"type": kind, "text": block, "env": env}
    return services


def test_render_has_worker_with_same_env_keys():
    services = _services((ROOT / "render.yaml").read_text())
    web, worker = services["aedrova-website"], services["aedrova-bud-worker"]
    assert worker["type"] == "worker"
    for line in (
        "runtime: docker",
        "branch: main",
        "plan: starter",
        "dockerfilePath: ./Dockerfile",
        "dockerContext: .",
        "dockerCommand: python -m aedrova_site.bud_worker",
    ):
        assert f"\n    {line}\n" in worker["text"]
    assert "healthCheckPath" not in worker["text"] and "domains" not in worker["text"]
    assert worker["env"] == web["env"]
    for provider in ("FIGMA", "GITHUB", "NOTION", "STRIPE", "VERCEL"):
        assert web["env"][f"AEDROVA_{provider}_BUD_WRITES"] == 'value: "true"'
    # Buffer stays off until its publishing passes staging.
    assert web["env"]["AEDROVA_BUFFER_BUD_WRITES"] == 'value: "false"'
    assert web["env"]["AEDROVA_BUD_TASKS_ENABLED"] == 'value: "false"'
    assert worker["env"]["AEDROVA_BUD_TASKS_ENABLED"] == 'value: "false"'
    assert worker["env"]["AEDROVA_DATABASE"] == "sync: false"
    assert worker["env"]["AEDROVA_ENCRYPTION_KEY"] == "sync: false"


def test_build_deps_wires_production_services_without_a_server(tmp_path):
    from cryptography.fernet import Fernet

    from aedrova_site.bud_connections import BudConnections
    from aedrova_site.bud_tasks.device import DeviceStore
    from aedrova_site.bud_tasks.loop import Deps as LoopDeps
    from aedrova_site.bud_tasks.model import BudModel
    from aedrova_site.bud_tasks.scheduler import Scheduler
    from aedrova_site.bud_tasks.store import TaskStore
    from aedrova_site.config import Config

    config = Config(
        database="sqlite:///" + str(tmp_path / "site.sqlite3"),
        encryption_key=Fernet.generate_key().decode(),
    )
    deps, close = bud_worker.build_deps(config)
    try:
        assert isinstance(deps, LoopDeps)
        assert isinstance(deps.tasks, TaskStore) and isinstance(deps.model, BudModel)
        assert isinstance(deps.connections, BudConnections)
        assert deps.connections.dots.connections is deps.connections
        assert deps.max_steps == config.bud_task_max_steps
        assert deps.tasks.lease(WORKER) is None
        assert isinstance(deps.scheduler, Scheduler)
        assert deps.scheduler.tick(time.time()) == 0
        assert isinstance(deps.devices, DeviceStore)
        assert deps.devices._end_in in deps.tasks.ended  # attached: an ended task expires steps
        assert deps.tasks.wake_device_tasks(deps.devices) == 0
    finally:
        close()
