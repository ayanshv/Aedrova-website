"""Staging entry point: the web server, with the Bud worker running beside it.

The staging service is a single web service, so the worker runs as a child of this process.
It is restarted if it stops. The web server never depends on it. Production keeps its own
worker service and does not use this file.
"""

import logging
import subprocess
import sys
import threading

from scripts import serve

LOG = logging.getLogger("aedrova.staging")
RESTART_SECONDS = 10


def keep_worker_running(stopping):
    while not stopping.is_set():
        try:
            process = subprocess.Popen([sys.executable, "-m", "aedrova_site.bud_worker"])
        except OSError as error:
            LOG.warning("The Bud worker could not start: %s", type(error).__name__)
            process = None
        if process is not None:
            try:
                code = process.wait()
            except Exception:  # never let the supervisor take the web server down
                code = None
            LOG.warning("The Bud worker stopped (%s); starting it again.", code)
        stopping.wait(RESTART_SECONDS)


def main():
    stopping = threading.Event()
    thread = threading.Thread(target=keep_worker_running, args=(stopping,), daemon=True)
    thread.start()
    try:
        serve.main()
    finally:
        stopping.set()


if __name__ == "__main__":
    main()
