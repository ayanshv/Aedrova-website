"""Turns due Bud monitors into Bud tasks, once per monitor and local date.

Two workers may tick at the same moment: ``claim_run`` lets only one of them create the
task, and the task's ``run_key`` is the backstop. Every due monitor a tick handles is
advanced afterwards, whatever happened, so one broken monitor never stalls the queue.
Logs name only monitor ids and error types, never goals or error messages.
"""

import logging
import time

from aedrova_site.bud_tasks import profiles, schedule
from aedrova_site.credential_patterns import credential_rules
from aedrova_site.store import Denied

LOG = logging.getLogger("aedrova.bud_scheduler")
SKIPPED = "Skipped {date}: the update was more than 6 hours late."
HAS_CREDENTIAL = "The goals look like they contain a credential. Remove it and turn it back on."


def request_text(monitor):
    return f"Daily update: {monitor['goals']}"


def create_task(tasks, monitor, bud, run_key):
    """The daily update task for one run of ``monitor``; a repeated ``run_key`` returns the
    existing task. Shared by scheduled runs and "Run it now"."""
    return tasks.create(
        monitor["workspace"],
        monitor["dot"],
        monitor["owner"],
        request_text(monitor),
        title=f"{profiles.display_name(bud)} daily update",
        origin="monitor",
        billing_workspace=monitor["billing_workspace"],
        reply_to=None,
        run_key=run_key,
    )


class Scheduler:
    def __init__(self, monitors, tasks, authority, activity, *, clock=time.time):
        self.monitors, self.tasks = monitors, tasks
        self.authority, self.activity, self.clock = authority, activity, clock

    def tick(self, now=None):
        """Handle every monitor due at ``now``; returns the number of tasks created."""
        now = int(schedule.as_utc(self.clock() if now is None else now).timestamp())
        created = 0
        for monitor in self.monitors.due(now):
            try:
                created += self._run(monitor, now)
            except Exception as error:  # one monitor's failure never stops the others
                LOG.warning("Bud monitor %s: run failed (%s)", monitor["id"], type(error).__name__)
        return created

    def _run(self, monitor, now):
        """1 when this call created the run's task, else 0. Always advances the monitor."""
        monitor_id, scheduled = monitor["id"], monitor["next_run"]
        local = schedule.local_date(scheduled, monitor["tz"])
        status, created = None, False
        try:
            try:
                bud = self.authority.check(monitor["workspace"], monitor["owner"], monitor["dot"])
            except Denied as error:
                self.monitors.pause(monitor_id, str(error))
                status = "paused"
                return 0
            if schedule.missed(scheduled, now):
                status = "skipped"
                self.activity.record(
                    monitor["workspace"],
                    "bud",
                    monitor["dot"],
                    "monitor_update",
                    SKIPPED.format(date=local),
                    details={"monitor": monitor_id, "local_date": local},
                    visible_to="workspace",
                    key=f"monitor-skipped:{monitor_id}:{local}",
                )
                return 0
            run_key = f"{monitor_id}:{local}"
            if not self.monitors.claim_run(monitor_id, local, scheduled) and not (
                # A claim with no task: its worker died before creating it. The run key keeps
                # this to one task even if that worker is only slow.
                self.monitors.open_claim(monitor_id, local)
                and self.tasks.by_run_key(run_key) is None
            ):
                return 0  # another worker has this run, or the monitor was turned off
            if credential_rules(request_text(monitor).encode()):
                self.monitors.pause(monitor_id, HAS_CREDENTIAL)
                status = "paused"
                return 0
            task = create_task(self.tasks, monitor, bud, run_key)
            created = True
            # Recorded apart from advance: a worker that lost the claim may advance first.
            self.monitors.record_run(monitor_id, local, status="created", task_id=task["id"])
            return 1
        except Exception:
            if status is None and not created:
                status = "failed"
            raise
        finally:
            self.monitors.advance(
                monitor_id,
                now,
                expected=scheduled,
                status=status,
                local_date=local if status else None,
            )
