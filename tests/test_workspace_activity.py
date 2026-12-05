from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from aedrova_site.bud_tasks.activity import KINDS, Activity
from aedrova_site.store import Denied, Store


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def activity(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'activity.db'}", Fernet.generate_key().decode())
    clock = Clock()
    log = Activity(store, clock=clock)
    log.clock_ref = clock
    return log


def test_record_and_search_by_words(activity):
    workspace, user = str(uuid4()), str(uuid4())
    other_workspace = str(uuid4())
    first = activity.record(
        workspace,
        "bud",
        "dot-1",
        "finding",
        "Checkout page fails on Safari",
        details={"browser": "Safari 18"},
        refs=("issue-12",),
    )
    activity.clock_ref.now += 10
    second = activity.record(
        workspace,
        "main",
        "agent",
        "deliverable",
        "Fixed checkout redirect",
        details={"pr": 42},
    )
    activity.record(workspace, "bud", "dot-1", "plan", "Draft the newsletter")
    activity.record(other_workspace, "bud", "dot-2", "finding", "Checkout page fails")

    assert first["kind"] == "finding"
    assert first["details"] == {"browser": "Safari 18"}
    assert first["refs"] == ["issue-12"]
    assert first["visible_to"] == "workspace"

    found = activity.search(workspace, user, "checkout")
    assert [row["id"] for row in found] == [second["id"], first["id"]]
    assert [row["id"] for row in activity.search(workspace, user, "checkout safari")] == [
        first["id"]
    ]
    assert [row["id"] for row in activity.search(workspace, user, "safari")] == [first["id"]]
    assert activity.search(workspace, user, "") == []
    assert len(activity.recent(workspace, user)) == 3
    assert len(activity.search(workspace, user, "checkout", limit=1)) == 1

    with pytest.raises(ValueError):
        activity.record(workspace, "bud", "dot-1", "gossip", "Not a kind")
    assert "monitor_update" in KINDS


def test_private_rows_hidden_from_other_users(activity):
    workspace, owner, other = str(uuid4()), str(uuid4()), str(uuid4())
    private = activity.record(
        workspace,
        "bud",
        "dot-1",
        "finding",
        "Salary spreadsheet reviewed",
        visible_to=f"user:{owner}",
    )
    assert [row["id"] for row in activity.search(workspace, owner, "salary")] == [private["id"]]
    assert activity.search(workspace, other, "salary") == []
    assert activity.recent(workspace, other) == []
    assert [row["id"] for row in activity.recent(workspace, owner)] == [private["id"]]


def test_channel_rows_need_channel_access(activity):
    workspace, user = str(uuid4()), str(uuid4())
    row = activity.record(
        workspace,
        "bud",
        "dot-1",
        "decision",
        "Launch moved to Friday",
        visible_to="channel:C123",
    )
    assert activity.search(workspace, user, "launch") == []
    assert activity.search(workspace, user, "launch", channels=("C999",)) == []
    assert activity.recent(workspace, user, channels=("C999",)) == []
    assert [r["id"] for r in activity.search(workspace, user, "launch", channels=("C123",))] == [
        row["id"]
    ]
    assert [r["id"] for r in activity.recent(workspace, user, channels=["C123"])] == [row["id"]]

    with pytest.raises(ValueError):
        activity.record(workspace, "bud", "dot-1", "decision", "x", visible_to="everyone")


def test_search_window_days(activity):
    workspace, user = str(uuid4()), str(uuid4())
    old = activity.record(workspace, "bud", "dot-1", "finding", "Invoice totals mismatch")
    activity.clock_ref.now += 31 * 86400
    fresh = activity.record(workspace, "bud", "dot-1", "finding", "Invoice totals match now")
    assert [row["id"] for row in activity.search(workspace, user, "invoice")] == [fresh["id"]]
    assert [row["id"] for row in activity.search(workspace, user, "invoice", days=40)] == [
        fresh["id"],
        old["id"],
    ]


def test_summary_rejects_credentials(activity):
    workspace = str(uuid4())
    with pytest.raises(Denied):
        activity.record(workspace, "bud", "dot-1", "finding", "Found key sk_live_" + "a" * 24)
    with pytest.raises(Denied):
        activity.record(
            workspace,
            "bud",
            "dot-1",
            "finding",
            "Found a key",
            details={"key": "sk_live_" + "b" * 24},
        )
    assert activity.recent(workspace, str(uuid4())) == []
