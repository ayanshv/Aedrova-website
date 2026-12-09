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


def leased_parent(tasks, worker="worker-p"):
    parent = new_task(tasks)
    assert tasks.lease(worker)["id"] == parent["id"]
    tasks.transition(parent["id"], "running", worker_id=worker)
    return parent


def parts(count):
    return [
        {"dot": str(uuid4()), "request": f"Part {n} of the work", "title": f"Part {n}"}
        for n in range(count)
    ]


def test_children_created_and_parent_waits(tasks):
    parent = leased_parent(tasks)
    children = tasks.create_children(parent["id"], parts(2), worker_id="worker-p")
    assert len(children) == 2
    for child in children:
        assert child["origin"] == "delegation"
        assert child["parent_id"] == parent["id"]
        assert child["reply_to"] is None
        assert child["state"] == "assigned"
        assert child["workspace"] == parent["workspace"]
        assert child["billing_workspace"] == parent["billing_workspace"]
        assert child["assigned_by"] == parent["assigned_by"]
    assert {c["title"] for c in children} == {"Part 0", "Part 1"}
    waiting = tasks.get(parent["id"])
    assert waiting["state"] == "waiting_for_children"
    assert waiting["lease_owner"] is None and waiting["lease_until"] is None
    assert {c["id"] for c in tasks.children(parent["id"])} == {c["id"] for c in children}
    assert tasks.children(children[0]["id"]) == []
    leased = {tasks.lease("worker-a")["id"], tasks.lease("worker-b")["id"]}
    assert leased == {c["id"] for c in children}  # the waiting parent is never leased
    assert tasks.lease("worker-c") is None


def test_create_children_is_fenced_and_needs_a_running_parent(tasks):
    parent = leased_parent(tasks)
    with pytest.raises(LeaseLost):
        tasks.create_children(parent["id"], parts(1), worker_id="worker-other")
    assert tasks.children(parent["id"]) == []
    assert tasks.get(parent["id"])["state"] == "running"
    with pytest.raises(ValueError):
        tasks.transition(parent["id"], "waiting_for_children", worker_id="worker-p")


def test_wake_parents_after_all_children_terminal(tasks):
    parent = leased_parent(tasks)
    first, second = tasks.create_children(parent["id"], parts(2), worker_id="worker-p")
    tasks.transition(first["id"], "running")
    tasks.transition(first["id"], "completed", result={"summary": "One"})
    assert tasks.wake_parents() == 0
    tasks.transition(second["id"], "failed", error="Could not finish")
    assert tasks.wake_parents() == 1
    woken = tasks.get(parent["id"])
    assert woken["state"] == "running"
    assert woken["children_ended"] == 2
    assert tasks.wake_parents() == 0
    assert tasks.lease("worker-q")["id"] == parent["id"]


def test_parent_not_woken_while_a_child_runs(tasks):
    parent = leased_parent(tasks)
    first, second = tasks.create_children(parent["id"], parts(2), worker_id="worker-p")
    tasks.transition(first["id"], "cancelled")
    tasks.transition(second["id"], "running")
    assert tasks.wake_parents() == 0
    assert tasks.get(parent["id"])["state"] == "waiting_for_children"
    tasks.transition(second["id"], "awaiting_approval")
    assert tasks.wake_parents() == 0


def test_waiting_parent_cannot_be_resumed_by_transition(tasks):
    parent = leased_parent(tasks)
    tasks.create_children(parent["id"], parts(1), worker_id="worker-p")
    with pytest.raises(ValueError):
        tasks.transition(parent["id"], "running")
    with pytest.raises(ValueError):
        tasks.transition(parent["id"], "completed")


def test_cancel_parent_cancels_children(tasks):
    parent = leased_parent(tasks)
    first, second, third = tasks.create_children(parent["id"], parts(3), worker_id="worker-p")
    tasks.transition(first["id"], "running")
    tasks.transition(first["id"], "completed", result={"summary": "Done"})
    tasks.transition(second["id"], "running")
    approval = tasks.request_approval(second["id"], 1, "Publish the post")
    tasks.lease("worker-c")
    tasks.cancel(parent["id"], parent["assigned_by"])
    assert tasks.get(parent["id"])["state"] == "cancelled"
    assert tasks.get(first["id"])["state"] == "completed"
    assert tasks.get(second["id"])["state"] == "cancelled"
    held = tasks.get(third["id"])
    assert held["state"] == "cancelled" and held["lease_owner"] is None
    assert tasks.pending_approval(second["id"]) is None
    with pytest.raises(ValueError):
        tasks.decide(approval["id"], parent["assigned_by"], True)
    with pytest.raises(LeaseLost):
        tasks.start_step(third["id"], "x", {}, worker_id="worker-c")


def test_cancelled_parent_never_woken(tasks):
    parent = leased_parent(tasks)
    (child,) = tasks.create_children(parent["id"], parts(1), worker_id="worker-p")
    tasks.lease("worker-c")
    tasks.cancel(parent["id"], parent["assigned_by"])
    with pytest.raises(LeaseLost):
        tasks.transition(child["id"], "completed", worker_id="worker-c")
    assert tasks.wake_parents() == 0
    assert tasks.get(parent["id"])["state"] == "cancelled"


def test_child_cannot_create_children(tasks):
    parent = leased_parent(tasks)
    (child,) = tasks.create_children(parent["id"], parts(1), worker_id="worker-p")
    assert tasks.lease("worker-c")["id"] == child["id"]
    tasks.transition(child["id"], "running", worker_id="worker-c")
    with pytest.raises(ValueError):
        tasks.create_children(child["id"], parts(1), worker_id="worker-c")
    assert tasks.children(child["id"]) == []
    assert tasks.get(child["id"])["state"] == "running"


def test_more_than_four_parts_refused(tasks):
    parent = leased_parent(tasks)
    with pytest.raises(ValueError):
        tasks.create_children(parent["id"], parts(5), worker_id="worker-p")
    with pytest.raises(ValueError):
        tasks.create_children(parent["id"], [], worker_id="worker-p")
    with pytest.raises(ValueError):
        tasks.create_children(parent["id"], [{"dot": str(uuid4())}], worker_id="worker-p")
    assert tasks.children(parent["id"]) == []
    assert tasks.get(parent["id"])["state"] == "running"
    assert len(tasks.create_children(parent["id"], parts(4), worker_id="worker-p")) == 4


def test_claim_topic_is_exclusive_and_released_on_terminal(tasks):
    workspace = str(uuid4())
    first = new_task(tasks, workspace=workspace)
    second = new_task(tasks, workspace=workspace)
    elsewhere = new_task(tasks)
    assert tasks.claim_topic(first["id"], "  Q3 Revenue   Report! ", worker_id=None) is None
    assert tasks.get(first["id"])["topic"] == "q3-revenue-report"
    assert tasks.claim_topic(first["id"], "q3 revenue report", worker_id=None) is None
    holder = tasks.claim_topic(second["id"], "Q3-revenue report", worker_id=None)
    assert holder["id"] == first["id"]
    assert tasks.get(second["id"])["topic"] is None
    assert tasks.claim_topic(elsewhere["id"], "q3 revenue report", worker_id=None) is None
    tasks.transition(first["id"], "running")
    tasks.transition(first["id"], "completed", result={"summary": "Done"})
    assert tasks.claim_topic(second["id"], "q3 revenue report", worker_id=None) is None
    assert tasks.get(second["id"])["topic"] == "q3-revenue-report"


def test_claim_topic_normalises_limits_and_is_fenced(tasks):
    task = new_task(tasks)
    assert tasks.claim_topic(task["id"], "!!! ---", worker_id=None) is None
    assert tasks.get(task["id"])["topic"] is None
    tasks.claim_topic(task["id"], "word " * 40, worker_id=None)
    topic = tasks.get(task["id"])["topic"]
    assert len(topic) <= 80 and not topic.endswith("-") and topic.startswith("word-word")
    tasks.lease("worker-a")
    with pytest.raises(LeaseLost):
        tasks.claim_topic(task["id"], "other", worker_id="worker-b")


def test_set_fit_validates_and_is_fenced(tasks):
    task = new_task(tasks)
    tasks.lease("worker-a")
    tasks.set_fit(task["id"], "collaborative", worker_id="worker-a")
    assert tasks.get(task["id"])["fit"] == "collaborative"
    with pytest.raises(ValueError):
        tasks.set_fit(task["id"], "great", worker_id="worker-a")
    with pytest.raises(LeaseLost):
        tasks.set_fit(task["id"], "capable", worker_id="worker-b")
    assert tasks.get(task["id"])["fit"] == "collaborative"


def test_set_handoff_round_trip_and_validation(tasks):
    task = new_task(tasks)
    tasks.lease("worker-a")
    dot = str(uuid4())
    tasks.set_handoff(
        task["id"], {"target": dot, "request": "Draft the post"}, worker_id="worker-a"
    )
    assert tasks.get(task["id"])["handoff"] == {
        "target": dot,
        "request": "Draft the post",
        "context": "",
    }
    main = {"target": "main", "request": "Build it", "context": "Found the bug in x.py"}
    tasks.set_handoff(task["id"], main, worker_id="worker-a")
    assert tasks.get(task["id"])["handoff"] == main
    assert tasks.listing(task["workspace"], task["assigned_by"])[0]["handoff"] == main
    for bad in (
        {"target": "someone", "request": "x"},
        {"target": "main", "request": "x" * 4001},
        {"target": "main", "request": "x", "context": "y" * 2001},
        {"target": "main", "request": "x", "extra": 1},
        {"target": "main"},
        "main",
    ):
        with pytest.raises(ValueError):
            tasks.set_handoff(task["id"], bad, worker_id="worker-a")
    with pytest.raises(Denied, match="credentials"):
        tasks.set_handoff(
            task["id"],
            {"target": "main", "request": "ghp_" + "a" * 36},
            worker_id="worker-a",
        )
    with pytest.raises(LeaseLost):
        tasks.set_handoff(task["id"], main, worker_id="worker-b")


def test_new_columns_are_added_to_an_existing_table(tmp_path):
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
                "billing_workspace TEXT NOT NULL, reply_to TEXT, conversation TEXT, "
                "retry_after BIGINT)"
            )
        )
    tasks = TaskStore(store)
    TaskStore(store)
    task = new_task(tasks)
    assert task["fit"] is None and task["topic"] is None and task["handoff"] is None
    assert task["children_ended"] is None


def test_wake_parents_when_a_child_is_blocked(tasks):
    parent = leased_parent(tasks)
    first, second = tasks.create_children(parent["id"], parts(2), worker_id="worker-p")
    tasks.transition(first["id"], "running")
    tasks.transition(first["id"], "completed", result={"summary": "One"})
    tasks.transition(second["id"], "blocked", error="Needs a connection")
    assert tasks.wake_parents() == 1
    woken = tasks.get(parent["id"])
    assert woken["state"] == "running" and woken["children_ended"] == 2


def test_blocked_task_releases_its_topic(tasks):
    workspace = str(uuid4())
    first = new_task(tasks, workspace=workspace)
    second = new_task(tasks, workspace=workspace)
    assert tasks.claim_topic(first["id"], "launch plan", worker_id=None) is None
    tasks.transition(first["id"], "blocked", error="Needs a connection")
    assert tasks.claim_topic(second["id"], "launch plan", worker_id=None) is None
    assert tasks.get(second["id"])["topic"] == "launch-plan"


def test_old_open_topic_index_is_replaced(tmp_path):
    from sqlalchemy import inspect, text

    store = Store(f"sqlite:///{tmp_path / 'idx.db'}", Fernet.generate_key().decode())
    TaskStore(store)
    with store.tx() as db:
        db.execute(text("DROP INDEX bud_tasks_open_topic2"))
        db.execute(
            text(
                "CREATE UNIQUE INDEX bud_tasks_open_topic ON bud_tasks(workspace,topic) "
                "WHERE topic IS NOT NULL AND state NOT IN ('completed','failed','cancelled')"
            )
        )
    tasks = TaskStore(store)
    with store.tx(write=False) as db:
        names = {index["name"] for index in inspect(db).get_indexes("bud_tasks")}
    assert "bud_tasks_open_topic" not in names and "bud_tasks_open_topic2" in names
    workspace = str(uuid4())
    first = new_task(tasks, workspace=workspace)
    second = new_task(tasks, workspace=workspace)
    tasks.claim_topic(first["id"], "launch plan", worker_id=None)
    tasks.transition(first["id"], "blocked")
    assert tasks.claim_topic(second["id"], "launch plan", worker_id=None) is None


def test_children_keep_part_order_within_one_second(tasks):
    # The fixed clock puts every part in the same second; ids are random uuids.
    for _ in range(5):
        parent = leased_parent(tasks)
        tasks.create_children(parent["id"], parts(4), worker_id="worker-p")
        titles = [child["title"] for child in tasks.children(parent["id"])]
        assert titles == ["Part 0", "Part 1", "Part 2", "Part 3"]
        for child in tasks.children(parent["id"]):
            tasks.cancel(child["id"], child["assigned_by"])


def test_part_column_is_added_once(tasks):
    TaskStore(tasks.store, clock=tasks.clock)  # a second start does not add the column again
    parent = leased_parent(tasks)
    tasks.create_children(parent["id"], parts(2), worker_id="worker-p")
    assert [c["title"] for c in tasks.children(parent["id"])] == ["Part 0", "Part 1"]


def test_ended_hooks_run_for_terminal_moves_and_cancelled_parts(tasks):
    seen = []
    tasks.ended.append(lambda db, task_id: seen.append(task_id))
    done = new_task(tasks)
    tasks.transition(done["id"], "planning")
    assert seen == []
    tasks.transition(done["id"], "completed", result={"summary": "ok"})
    assert seen == [done["id"]]
    parent = leased_parent(tasks)
    children = tasks.create_children(parent["id"], parts(2), worker_id="worker-p")
    seen.clear()
    tasks.cancel(parent["id"], parent["assigned_by"])
    assert sorted(seen) == sorted([parent["id"], *(child["id"] for child in children)])


def device_store(tasks):
    from aedrova_site.bud_tasks.device import DeviceStore

    devices = DeviceStore(tasks.store, clock=tasks.clock)
    devices.attach(tasks)
    return devices


def waiting_for_app(tasks, devices, worker="worker-p"):
    """A running task that asked the desktop for one browser step and now waits for it."""
    task = leased_parent(tasks, worker)
    step = devices.enqueue(task["id"], task["workspace"], task["assigned_by"], "read", {}, "step-1")
    tasks.transition(task["id"], "waiting_for_app", worker_id=worker)
    return task, step


def test_waiting_for_app_transitions(tasks):
    assert "waiting_for_app" in STATES
    devices = device_store(tasks)
    task, _ = waiting_for_app(tasks, devices)
    waiting = tasks.get(task["id"])
    assert waiting["state"] == "waiting_for_app"
    assert waiting["lease_owner"] is None and waiting["attempts"] == 0
    assert tasks.lease("worker-q") is None  # not leasable
    with pytest.raises(ValueError):
        tasks.transition(task["id"], "running")  # only a finished step wakes it
    with pytest.raises(ValueError):
        tasks.transition(task["id"], "completed")
    assigned = new_task(tasks)
    with pytest.raises(ValueError):
        tasks.transition(assigned["id"], "waiting_for_app")  # only from running


def test_wake_device_tasks_after_step_finished_or_expired(tasks):
    devices = device_store(tasks)
    task, step = waiting_for_app(tasks, devices)
    other, _ = waiting_for_app(tasks, devices, worker="worker-o")
    assert tasks.wake_device_tasks(devices) == 0  # both still pending
    devices.beat(task["assigned_by"], "desktop-1")
    claimed = devices.claim(task["assigned_by"], "desktop-1")
    assert claimed["id"] == step["id"]
    assert tasks.wake_device_tasks(devices) == 0  # claimed, not finished
    devices.finish(step["id"], task["assigned_by"], "desktop-1", "Page text", True)
    assert tasks.wake_device_tasks(devices) == 1
    woken = tasks.get(task["id"])
    assert woken["state"] == "running" and woken["lease_owner"] is None
    assert tasks.get(other["id"])["state"] == "waiting_for_app"
    tasks.clock_ref.now += 601  # the other step is never picked up
    assert tasks.wake_device_tasks(devices) == 1
    assert tasks.get(other["id"])["state"] == "running"
    assert tasks.wake_device_tasks(devices) == 0
    assert {tasks.lease("w1")["id"], tasks.lease("w2")["id"]} == {task["id"], other["id"]}


def test_waiting_for_app_task_can_be_cancelled_and_is_never_woken(tasks):
    devices = device_store(tasks)
    task, step = waiting_for_app(tasks, devices)
    tasks.cancel(task["id"], task["assigned_by"])
    assert tasks.get(task["id"])["state"] == "cancelled"
    assert devices.get(step["id"])["state"] == "expired"  # the ended hook ran
    assert tasks.wake_device_tasks(devices) == 0
    assert tasks.get(task["id"])["state"] == "cancelled"
