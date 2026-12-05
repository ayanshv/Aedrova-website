from uuid import uuid4

import pytest
from cryptography.fernet import Fernet

from aedrova_site.bud_tasks.store import STATES, LeaseLost, TaskStore
from aedrova_site.store import Denied, Store


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


@pytest.fixture
def tasks(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'tasks.db'}", Fernet.generate_key().decode())
    clock = Clock()
    task_store = TaskStore(store, clock=clock)
    task_store.clock_ref = clock
    return task_store


def new_task(tasks, assigned_by=None, workspace=None, dot=None):
    workspace = workspace or str(uuid4())
    return tasks.create(
        workspace,
        dot or str(uuid4()),
        assigned_by or str(uuid4()),
        "Summarize open issues",
        title="Issue summary",
        billing_workspace=workspace,
    )


def test_create_starts_assigned_and_lists_for_assigner(tasks):
    workspace, user, other = str(uuid4()), str(uuid4()), str(uuid4())
    task = new_task(tasks, assigned_by=user, workspace=workspace)
    assert task["state"] == "assigned"
    assert task["origin"] == "chat"
    assert task["title"] == "Issue summary"
    assert task["billing_workspace"] == workspace
    assert tasks.get(task["id"])["request"] == "Summarize open issues"
    new_task(tasks, assigned_by=other, workspace=workspace)
    listed = tasks.listing(workspace, user)
    assert [row["id"] for row in listed] == [task["id"]]
    assert tasks.listing(workspace, user, dot=str(uuid4())) == []
    assert [r["id"] for r in tasks.listing(workspace, user, dot=task["dot"])] == [task["id"]]
    assert "assigned" in STATES and "cancelled" in STATES


def test_illegal_transition_rejected(tasks):
    task = new_task(tasks)
    tasks.transition(task["id"], "running")
    tasks.transition(task["id"], "completed", result={"summary": "Done"})
    done = tasks.get(task["id"])
    assert done["state"] == "completed"
    assert done["result"] == {"summary": "Done"}
    with pytest.raises(ValueError):
        tasks.transition(task["id"], "running")
    with pytest.raises(ValueError):
        tasks.transition(task["id"], "not-a-state")


def test_lease_is_exclusive_and_expires(tasks):
    task = new_task(tasks)
    leased = tasks.lease("worker-a", seconds=120)
    assert leased["id"] == task["id"]
    assert leased["attempts"] == 1
    assert tasks.lease("worker-b", seconds=120) is None
    tasks.renew(task["id"], "worker-a", seconds=120)
    with pytest.raises(LeaseLost):
        tasks.renew(task["id"], "worker-b")
    tasks.clock_ref.now += 121
    again = tasks.lease("worker-b", seconds=120)
    assert again["id"] == task["id"]
    assert again["attempts"] == 2
    tasks.release(task["id"], "worker-b")
    assert tasks.lease("worker-c")["id"] == task["id"]


def test_lease_skips_unleasable_states(tasks):
    task = new_task(tasks)
    tasks.transition(task["id"], "running")
    tasks.request_approval(task["id"], 1, "Close issue #4")
    assert tasks.lease("worker-a") is None


def test_step_idempotency_key_is_stable(tasks):
    task = new_task(tasks)
    first = tasks.start_step(task["id"], "github.issues.close", {"number": 4})
    assert first["idempotency_key"] == f"{task['id']}:1"
    assert first["state"] == "started"
    assert first["input_hash"] == tasks.start_step(task["id"], "x", {"number": 4})["input_hash"]
    tasks.finish_step(first["id"], "done", external_ref="issue/4", summary="Closed #4")
    second = tasks.steps(task["id"])[1]
    assert second["idempotency_key"] == f"{task['id']}:2"
    assert tasks.open_step(task["id"])["id"] == second["id"]
    tasks.finish_step(second["id"], "failed")
    assert tasks.open_step(task["id"]) is None
    assert tasks.steps(task["id"])[0]["external_ref"] == "issue/4"
    with pytest.raises(ValueError):
        tasks.finish_step(first["id"], "done")


def test_approval_round_trip(tasks):
    task = new_task(tasks)
    tasks.transition(task["id"], "running")
    approval = tasks.request_approval(task["id"], 1, "Refund $20 to the customer")
    assert approval["state"] == "pending"
    assert tasks.get(task["id"])["state"] == "awaiting_approval"
    assert tasks.pending_approval(task["id"])["id"] == approval["id"]
    decider = str(uuid4())
    tasks.decide(approval["id"], decider, True)
    assert tasks.get(task["id"])["state"] == "running"
    assert tasks.pending_approval(task["id"]) is None
    with pytest.raises(ValueError):
        tasks.decide(approval["id"], decider, True)
    rejected = tasks.request_approval(task["id"], 2, "Publish the post")
    tasks.decide(rejected["id"], decider, False)
    assert tasks.get(task["id"])["state"] == "running"


def test_cancel_only_by_assigner_or_admin_flag(tasks):
    user = str(uuid4())
    task = new_task(tasks, assigned_by=user)
    with pytest.raises(Denied):
        tasks.cancel(task["id"], str(uuid4()))
    tasks.cancel(task["id"], user)
    assert tasks.get(task["id"])["state"] == "cancelled"
    other = new_task(tasks)
    tasks.cancel(other["id"], str(uuid4()), is_admin=True)
    assert tasks.get(other["id"])["state"] == "cancelled"


def test_stale_worker_is_fenced_after_takeover(tasks):
    task = new_task(tasks)
    tasks.lease("worker-a", seconds=120)
    step = tasks.start_step(task["id"], "notion.page.create", {"t": 1}, worker_id="worker-a")
    tasks.clock_ref.now += 121
    tasks.lease("worker-b", seconds=120)
    with pytest.raises(LeaseLost):
        tasks.start_step(task["id"], "notion.page.create", {"t": 2}, worker_id="worker-a")
    with pytest.raises(LeaseLost):
        tasks.finish_step(step["id"], "done", worker_id="worker-a")
    with pytest.raises(LeaseLost):
        tasks.transition(task["id"], "completed", worker_id="worker-a")
    with pytest.raises(LeaseLost):
        tasks.request_approval(task["id"], 1, "Publish", worker_id="worker-a")
    assert len(tasks.steps(task["id"])) == 1
    tasks.finish_step(step["id"], "done", worker_id="worker-b")
    tasks.transition(task["id"], "running", worker_id="worker-b")


def test_expired_lease_is_fenced_even_before_takeover(tasks):
    task = new_task(tasks)
    tasks.lease("worker-a", seconds=120)
    tasks.clock_ref.now += 121
    with pytest.raises(LeaseLost):
        tasks.start_step(task["id"], "x", {}, worker_id="worker-a")


def test_start_step_rejects_unleasable_task(tasks):
    task = new_task(tasks)
    tasks.transition(task["id"], "running")
    tasks.request_approval(task["id"], 1, "Refund $20")
    with pytest.raises(ValueError):
        tasks.start_step(task["id"], "x", {})
    tasks.cancel(task["id"], task["assigned_by"])
    with pytest.raises(ValueError):
        tasks.start_step(task["id"], "x", {})


def test_unleasable_transitions_clear_the_lease(tasks):
    task = new_task(tasks)
    tasks.lease("worker-a")
    tasks.transition(task["id"], "running", worker_id="worker-a")
    assert tasks.get(task["id"])["lease_owner"] == "worker-a"
    tasks.transition(task["id"], "blocked", worker_id="worker-a")
    blocked = tasks.get(task["id"])
    assert blocked["lease_owner"] is None and blocked["lease_until"] is None
    tasks.transition(task["id"], "running")
    tasks.lease("worker-b")
    tasks.request_approval(task["id"], 1, "Publish", worker_id="worker-b")
    assert tasks.get(task["id"])["lease_owner"] is None
    other = new_task(tasks)
    tasks.lease("worker-c")
    tasks.transition(other["id"], "failed", error="Gave up", worker_id="worker-c")
    done = tasks.get(other["id"])
    assert done["lease_owner"] is None and done["lease_until"] is None


def test_cancel_marks_pending_approvals_cancelled(tasks):
    task = new_task(tasks)
    tasks.transition(task["id"], "running")
    approval = tasks.request_approval(task["id"], 1, "Refund $20")
    tasks.cancel(task["id"], task["assigned_by"])
    assert tasks.pending_approval(task["id"]) is None
    with pytest.raises(ValueError):
        tasks.decide(approval["id"], task["assigned_by"], True)


def test_create_keeps_the_question_it_answers(tasks):
    question = str(uuid4())
    workspace = str(uuid4())
    task = tasks.create(
        workspace,
        str(uuid4()),
        str(uuid4()),
        "Summarize open issues",
        title="Issue summary",
        billing_workspace=workspace,
        reply_to=question,
    )
    assert task["reply_to"] == question
    assert tasks.get(task["id"])["reply_to"] == question
    assert new_task(tasks)["reply_to"] is None


def test_reply_to_column_is_added_to_an_existing_table(tmp_path):
    from sqlalchemy import text

    store = Store(f"sqlite:///{tmp_path / 'old.db'}", Fernet.generate_key().decode())
    with store.tx() as db:
        db.execute(
            text(
                "CREATE TABLE bud_tasks (id TEXT PRIMARY KEY, workspace TEXT NOT NULL, "
                "dot TEXT NOT NULL, assigned_by TEXT NOT NULL, parent_id TEXT, "
                "title TEXT NOT NULL, request TEXT NOT NULL, state TEXT NOT NULL "
                "DEFAULT 'assigned', plan TEXT, result TEXT, error TEXT, attempts INTEGER "
                "NOT NULL DEFAULT 0, lease_owner TEXT, lease_until BIGINT, created BIGINT "
                "NOT NULL, updated BIGINT NOT NULL, origin TEXT NOT NULL DEFAULT 'chat', "
                "billing_workspace TEXT NOT NULL)"
            )
        )
    tasks = TaskStore(store)
    TaskStore(store)
    assert new_task(tasks)["reply_to"] is None


def test_step_keeps_validated_input_and_call(tasks):
    task = new_task(tasks)
    step = tasks.start_step(task["id"], "stripe.refund", {"payment": "pi_1"}, call_id="call_9")
    assert step["input"] == {"payment": "pi_1"} and step["call_id"] == "call_9"
    assert tasks.open_step(task["id"])["input"] == {"payment": "pi_1"}
    assert tasks.steps(task["id"])[0]["input"] == {"payment": "pi_1"}
    assert tasks.step_for_call(task["id"], "call_9")["id"] == step["id"]
    assert tasks.step_for_call(task["id"], "call_other") is None


def test_step_input_with_a_credential_is_refused(tasks):
    task = new_task(tasks)
    with pytest.raises(Denied, match="credentials"):
        tasks.start_step(task["id"], "notion.create_page", {"body": "ghp_" + "a" * 36})
    assert tasks.steps(task["id"]) == []


def test_conversation_round_trip_is_fenced_and_hidden_from_the_task(tasks):
    task = new_task(tasks)
    assert tasks.conversation(task["id"]) is None
    tasks.lease("worker-a")
    tasks.save_conversation(task["id"], {"items": [{"role": "user"}]}, worker_id="worker-a")
    assert tasks.conversation(task["id"]) == {"items": [{"role": "user"}]}
    assert "conversation" not in tasks.get(task["id"])
    with pytest.raises(LeaseLost):
        tasks.save_conversation(task["id"], {}, worker_id="worker-b")
    with pytest.raises(Denied, match="credentials"):
        tasks.save_conversation(task["id"], {"x": "ghp_" + "a" * 36}, worker_id="worker-a")


def test_approval_with_a_chosen_id_and_lookup(tasks):
    task = new_task(tasks)
    tasks.transition(task["id"], "running")
    assert tasks.approval("missing") is None
    approval = tasks.request_approval(task["id"], 1, "Publish", approval_id="fixed-id")
    assert approval["id"] == "fixed-id"
    assert tasks.approval("fixed-id")["state"] == "pending"


def test_assigned_task_can_be_blocked(tasks):
    task = new_task(tasks)
    tasks.transition(task["id"], "blocked", error="You are no longer a member of this workspace.")
    assert tasks.get(task["id"])["state"] == "blocked"


def test_defer_releases_and_hides_until_retry_time(tasks):
    task = new_task(tasks)
    tasks.lease("worker-a")
    tasks.transition(task["id"], "running", worker_id="worker-a")
    until = tasks.now() + 60
    tasks.defer(task["id"], until, worker_id="worker-a")
    deferred = tasks.get(task["id"])
    assert deferred["state"] == "running" and deferred["retry_after"] == until
    assert deferred["lease_owner"] is None
    assert tasks.lease("worker-b") is None
    tasks.clock_ref.now += 61
    assert tasks.lease("worker-b")["id"] == task["id"]
    with pytest.raises(LeaseLost):
        tasks.defer(task["id"], until, worker_id="worker-a")


def test_listing_does_not_read_the_conversation(tasks):
    task = new_task(tasks)
    tasks.lease("worker-a")
    tasks.save_conversation(task["id"], {"items": []}, worker_id="worker-a")
    listed = tasks.listing(task["workspace"], task["assigned_by"])
    assert "conversation" not in listed[0]
    assert "conversation" not in tasks.get(task["id"])


def test_encrypted_content_is_not_credential_checked(tasks):
    task = new_task(tasks)
    tasks.lease("worker-a")
    blob = {"items": [{"type": "reasoning", "encrypted_content": "AKIA" + "ABCDEFGHIJKLMNOP"}]}
    tasks.save_conversation(task["id"], blob, worker_id="worker-a")
    assert tasks.conversation(task["id"]) == blob


def test_lease_fails_a_task_that_kept_stopping(tasks):
    task = new_task(tasks)
    for _ in range(5):
        assert tasks.lease("worker-a", seconds=10)["id"] == task["id"]
        tasks.clock_ref.now += 11  # the worker died without releasing
    assert tasks.get(task["id"])["attempts"] == 5
    assert tasks.lease("worker-b") is None
    stopped = tasks.get(task["id"])
    assert stopped["state"] == "failed"
    assert stopped["error"] == "This task kept stopping unexpectedly."
    assert stopped["lease_owner"] is None


def test_exhausted_task_is_not_failed_while_another_worker_holds_it(tasks):
    task = new_task(tasks)
    for _ in range(4):
        tasks.lease("worker-a", seconds=10)
        tasks.clock_ref.now += 11
    tasks.lease("worker-a", seconds=60)  # fifth attempt, still running
    assert tasks.lease("worker-b") is None
    held = tasks.get(task["id"])
    assert held["state"] == "assigned" and held["lease_owner"] == "worker-a"
    tasks.renew(task["id"], "worker-a", 60)


def test_approval_and_defer_reset_attempts(tasks):
    task = new_task(tasks)
    for _ in range(4):
        tasks.lease("worker-a", seconds=10)
        tasks.clock_ref.now += 11
    tasks.lease("worker-a")
    tasks.transition(task["id"], "running", worker_id="worker-a")
    tasks.defer(task["id"], tasks.now(), worker_id="worker-a")
    assert tasks.get(task["id"])["attempts"] == 0
    for _ in range(4):
        tasks.lease("worker-a", seconds=10)
        tasks.clock_ref.now += 11
    tasks.lease("worker-a")
    tasks.request_approval(task["id"], 1, "Create page", worker_id="worker-a")
    assert tasks.get(task["id"])["attempts"] == 0
