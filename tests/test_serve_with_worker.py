"""Staging runs the Bud worker beside the web server in one container."""

import threading

from scripts import serve_with_worker


def test_the_worker_starts_beside_the_server_and_is_restarted_if_it_stops(monkeypatch):
    started, served = [], threading.Event()

    class Process:
        def __init__(self, command):
            started.append(command)
            if len(started) == 2:
                served.set()

        def wait(self):
            return 1  # the worker stopped

        def terminate(self):
            pass

    monkeypatch.setattr(serve_with_worker.subprocess, "Popen", Process)
    monkeypatch.setattr(serve_with_worker, "RESTART_SECONDS", 0)
    monkeypatch.setattr(serve_with_worker.serve, "main", lambda: served.wait(5))
    serve_with_worker.main()
    assert started[0][1:] == ["-m", "aedrova_site.bud_worker"]
    assert len(started) >= 2  # it came back after stopping


def test_the_server_still_runs_when_the_worker_cannot_start(monkeypatch):
    ran = []

    def broken(command):
        raise OSError("no python")

    monkeypatch.setattr(serve_with_worker.subprocess, "Popen", broken)
    monkeypatch.setattr(serve_with_worker, "RESTART_SECONDS", 0)
    monkeypatch.setattr(serve_with_worker.serve, "main", lambda: ran.append(True))
    serve_with_worker.main()
    assert ran == [True]
