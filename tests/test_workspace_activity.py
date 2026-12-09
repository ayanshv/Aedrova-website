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
        first["id"],
        second["id"],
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


def test_search_matches_any_word_of_a_raw_request(activity):
    workspace, user = str(uuid4()), str(uuid4())
    entry = activity.record(
        workspace, "bud", "dot-1", "finding", "Stripe revenue down 12% vs September"
    )
    activity.record(workspace, "bud", "dot-1", "plan", "Draft the newsletter")
    found = activity.search(
        workspace, user, "review last 30 days of Stripe and report revenue change"
    )
    assert [row["id"] for row in found] == [entry["id"]]
    assert activity.search(workspace, user, "the and of a 30") == []


def test_search_ranks_entries_matching_more_words_first(activity):
    workspace, user = str(uuid4()), str(uuid4())
    both = activity.record(workspace, "bud", "dot-1", "finding", "Stripe revenue fell")
    activity.clock_ref.now += 10
    one = activity.record(workspace, "bud", "dot-1", "finding", "Stripe payout delayed")
    found = activity.search(workspace, user, "stripe revenue")
    assert [row["id"] for row in found] == [both["id"], one["id"]]


def test_record_requires_known_actor_kind(activity):
    workspace = str(uuid4())
    for kind in ("main", "bud", "person"):
        activity.record(workspace, kind, "someone", "action", "Did a thing")
    with pytest.raises(ValueError):
        activity.record(workspace, "robot", "someone", "action", "Did a thing")


def test_reads_require_a_user_and_visibility_requires_an_id(activity):
    workspace = str(uuid4())
    for user in (None, ""):
        with pytest.raises(ValueError):
            activity.search(workspace, user, "anything")
        with pytest.raises(ValueError):
            activity.recent(workspace, user)
    for visible_to in ("user:", "user:  ", "channel:", "channel: "):
        with pytest.raises(ValueError):
            activity.record(workspace, "bud", "dot-1", "action", "x", visible_to=visible_to)


def test_refs_reject_credentials(activity):
    workspace = str(uuid4())
    with pytest.raises(Denied):
        activity.record(
            workspace, "bud", "dot-1", "finding", "Found a key", refs=("sk_live_" + "c" * 24,)
        )
    assert activity.recent(workspace, str(uuid4())) == []


def test_details_keep_unicode(activity):
    row = activity.record(
        str(uuid4()), "bud", "dot-1", "finding", "Café totals", details={"note": "café"}
    )
    assert row["details"] == {"note": "café"}
