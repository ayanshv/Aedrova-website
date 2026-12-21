"""Background worker that advances Bud tasks without any open desktop app.

It leases one task at a time, runs it with the agent loop, renews the lease while the loop
runs and releases it afterwards. Logs name only the task id and its resulting state, never
request text, tool input or tokens. SIGTERM lets the current task finish, then the worker exits.
"""

import logging
import os
import signal
import socket
import sys
import threading
import time
from types import SimpleNamespace
from uuid import uuid4

from aedrova_site.bud_tasks import channel
from aedrova_site.bud_tasks.loop import Deps, run_task
from aedrova_site.bud_tasks.store import LeaseLost
from aedrova_site.config import Config

LOG = logging.getLogger("aedrova.bud_worker")
LEASE_SECONDS = 120
RENEW_EVERY = 30
IDLE_SECONDS = 2


def worker_id():
    return f"{socket.gethostname()}:{os.getpid()}:{uuid4().hex[:8]}"


def build_deps(config):
    """Build production dependencies without an HTTP server. Returns (deps, close)."""
    from aedrova_site.bud_connections import BudConnections
    from aedrova_site.bud_tasks.activity import Activity
    from aedrova_site.bud_tasks.authority import Authority
    from aedrova_site.bud_tasks.device import DeviceStore
    from aedrova_site.bud_tasks.model import BudModel
    from aedrova_site.bud_tasks.monitors import MonitorStore
    from aedrova_site.bud_tasks.personal import PersonalScheduler
    from aedrova_site.bud_tasks.profile_store import ProfileStore
    from aedrova_site.bud_tasks.scheduler import Scheduler
    from aedrova_site.bud_tasks.store import TaskStore
    from aedrova_site.dots import DotService
    from aedrova_site.services import Identity
    from aedrova_site.store import Store

    store = Store(
        config.database,
        config.encryption_key,
        usage_limits=config.usage_limits,
        company_budget=config.company_budget_microusd,
        free_pool=config.free_pool_microusd,
        free_enabled=config.free_enabled,
        early_access_enabled=config.early_access_enabled,
        hierarchy_enabled=config.space_hierarchy_enabled,
        personal_billing_enabled=config.personal_billing_enabled,
        alert_thresholds=config.budget_alert_thresholds,
        pool_size=config.db_pool_size,
        max_overflow=config.db_max_overflow,
        pool_timeout=config.db_pool_timeout,
        development_ai=config.development_ai,
    )
    identity = Identity(config)
    dots = DotService(config, store, identity)
    dots.connections = BudConnections(dots)
    tasks, activity, authority = TaskStore(store), Activity(store), Authority(store)
    devices = DeviceStore(store)
    devices.attach(tasks)  # a task that ends expires its browser steps
    # A channel task's state shows in its conversation.
    tasks.moved.append(channel.publisher(SimpleNamespace(tasks=tasks, authority=authority)))
    monitors = MonitorStore(store)
    deps = Deps(
        tasks=tasks,
        activity=activity,
        model=BudModel(config, store),
        authority=authority,
        connections=dots.connections,
        max_steps=config.bud_task_max_steps,
        monitors=monitors,
        devices=devices,
        bud_profiles=ProfileStore(store),
        personal_scheduler=PersonalScheduler(store),
        scheduler=Scheduler(monitors, tasks, authority, activity),
    )

    def close():
        identity.close()
        store.engine.dispose()

    return deps, close


def _renew(deps, task_id, worker, done, every):
    while not done.wait(every):
        try:
            deps.tasks.renew(task_id, worker, LEASE_SECONDS)
        except LeaseLost:
            LOG.info("Bud task %s: lease lost", task_id)
            return
        except Exception as error:  # a brief database error; try again next interval
            LOG.warning("Bud task %s: lease renewal failed (%s)", task_id, type(error).__name__)


def run_once(deps, worker, *, renew_every=RENEW_EVERY):
    """Lease and run at most one task. Returns False when there was nothing to do.

    Parents whose delegated parts have all ended are woken first, then tasks whose browser step
    on the desktop has finished or expired, so they can be leased; then due monitors become
    tasks. A scheduler error is logged by type and never stops
    leasing. An unexpected error from the loop is re-raised after the lease is released.
    """
    deps.tasks.wake_parents()
    devices = getattr(deps, "devices", None)
    if devices is not None:
        deps.tasks.wake_device_tasks(devices)
    scheduler = getattr(deps, "scheduler", None)
    if scheduler is not None:
        try:
            scheduler.tick(time.time())
        except Exception as error:
            LOG.warning("Bud scheduler tick failed (%s)", type(error).__name__)
    task = deps.tasks.lease(worker, seconds=LEASE_SECONDS)
    if task is None:
        return False
    task_id = task["id"]
    done = threading.Event()
    renewer = threading.Thread(
        target=_renew, args=(deps, task_id, worker, done, renew_every), daemon=True
    )
    renewer.start()
    try:
        state = run_task(task, deps, worker)
    except Exception as error:  # run_task handles its own errors; serve() backs off on this
        LOG.error("Bud task %s: error (%s)", task_id, type(error).__name__)
        raise
    finally:
        done.set()
        renewer.join()
        try:
            deps.tasks.release(task_id, worker)
        except Exception as error:
            LOG.warning("Bud task %s: release failed (%s)", task_id, type(error).__name__)
    LOG.info("Bud task %s: %s", task_id, state)
    return True


def serve(deps, worker, stop, *, idle=IDLE_SECONDS):
    """Process tasks until ``stop`` is set; a task already running always finishes first."""
    while not stop.is_set():
        try:
            busy = run_once(deps, worker)
        except Exception as error:  # a database outage or a crashed task: back off, then retry
            LOG.warning("Bud worker paused after an error (%s)", type(error).__name__)
            busy = False
        if not busy:
            stop.wait(idle)


def install_signals(stop):
    for number in (signal.SIGTERM, signal.SIGINT):
        signal.signal(number, lambda *_: stop.set())


def main(*, build=build_deps):
    if not logging.getLogger().handlers:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
    LOG.setLevel(logging.INFO)
    # Request URLs contain private mission queries and provider resource names.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    config = Config.load()
    stop = threading.Event()
    install_signals(stop)
    if not config.bud_tasks_enabled:
        # Exiting would make the host restart the worker in a loop, so it idles until SIGTERM.
        LOG.info("Bud tasks are off (AEDROVA_BUD_TASKS_ENABLED); the worker is idle.")
        while not stop.wait(60):
            pass
        return 0
    deps, close = build(config)
    worker = worker_id()
    LOG.info("Bud worker %s started", worker)
    scheduler = getattr(deps, "personal_scheduler", None)
    if scheduler is not None:
        monitor = threading.Thread(target=scheduler.serve, args=(stop,), name="public-monitors")
        monitor.start()
    try:
        serve(deps, worker, stop)
    finally:
        if scheduler is not None:
            stop.set()
            monitor.join()
        close()
    LOG.info("Bud worker %s stopped", worker)
    return 0


if __name__ == "__main__":
    sys.exit(main())
