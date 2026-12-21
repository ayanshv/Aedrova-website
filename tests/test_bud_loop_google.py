"""Per-call risk, stale guards and file cards: a fake Google Docs tool drives the real loop."""

import pytest
from test_bud_loop import (
    WORKER,
    Crash,
    ScriptedModel,
    assess,
    call,
    env,  # noqa: F401
    finish,
    tool_outputs,
)

from aedrova_site.bud_tasks.loop import NOT_COMPLETED, NOT_CONFIRMED, run_task
from aedrova_site.bud_tasks.profile_store import ProfileStore
from aedrova_site.bud_tools import registry
from aedrova_site.bud_tools.http import Uncertain
from aedrova_site.bud_tools.registry import Stale, Tool
from aedrova_site.store import Denied

ROW = {"provider": "google", "resource": "google-account"}
FILES = {"doc-created": "created", "doc-picked": "picked"}
SECRET = "ghp_" + "a" * 36
UNSET = object()


class FakeDocs:
    """A Google Docs edit: risk from the file list, a card and revision guard per proposal."""

    def __init__(self, risk=UNSET):
        self.revision = {"doc-created": "r1", "doc-picked": "r1"}
        self.runs, self.proposals, self.risk = [], [], risk
        self.refuse = None
        self.card_extra = {}

    def risk_for(self, workspace, input):
        if self.risk is not UNSET:
            return self.risk
        return "low" if FILES.get(input["file"]) == "created" else "consequential"

    def propose(self, client, token, resource, input):
        if self.refuse:
            raise Denied(self.refuse)
        revision = self.revision[input["file"]]
        self.proposals.append(revision)
        card = {
            "kind": "google_doc",
            "file": input["file"],
            "revision": revision,
            "change": input["text"],
            **self.card_extra,
        }
        return card, revision

    def run(self, client, token, resource, input, key, guard=None):
        if guard is not None and guard != self.revision[input["file"]]:
            raise Stale()
        self.runs.append((dict(input), guard))
        return {
            "id": input["file"],
            "url": "https://docs.google.com/document/d/" + input["file"],
            "card": {"kind": "google_doc", "file": input["file"], "title": "Plan"},
        }

    def verify(self, client, token, resource, result):
        return True

    def find(self, client, token, resource, key, input=None):
        return None


def docs_tool(fake):
    return Tool(
        name="google_docs.test_edit",
        provider="google_docs",
        title="Edit document",
        description="Add text to a Google Doc.",
        schema={
            "type": "object",
            "properties": {
                "file": {"type": "string", "maxLength": 100},
                "text": {"type": "string", "maxLength": 2000},
            },
            "required": ["file", "text"],
        },
        effect="write",
        risk="consequential",
        scopes=frozenset(),
        run=fake.run,
        verify=fake.verify,
        find=fake.find,
        risk_for=fake.risk_for,
        propose=fake.propose,
    )


@pytest.fixture
def docs(env):  # noqa: F811
    fake = FakeDocs()
    tool = registry.register(docs_tool(fake))
    env.toolset.available.append((tool, ROW))
    yield fake
    registry._TOOLS.pop(tool.name, None)


def edit(file, text="Add the Q3 goals", call_id=None):
    return call("google_docs__test_edit", {"file": file, "text": text}, call_id=call_id)


def test_low_risk_edit_of_a_created_file_runs_without_asking(env, docs):  # noqa: F811
    model = ScriptedModel(assess(), edit("doc-created"), finish("Added the goals."))
    task = env.task()

    assert run_task(task, env.deps(model), WORKER) == "completed"

    assert docs.runs == [({"file": "doc-created", "text": "Add the Q3 goals"}, None)]
    assert docs.proposals == []
    assert env.tasks.pending_approval(task["id"]) is None
    [step] = env.tasks.steps(task["id"])
    assert step["state"] == "done"
    assert step["card"] == {"kind": "google_doc", "file": "doc-created", "title": "Plan"}


def test_edit_of_a_picked_file_asks_with_a_card_and_text_preview(env, docs):  # noqa: F811
    model = ScriptedModel(assess(), edit("doc-picked", call_id="call_edit"))
    task = env.task()

    assert run_task(task, env.deps(model), WORKER) == "awaiting_approval"

    assert docs.runs == []
    approval = env.tasks.pending_approval(task["id"])
    assert approval["card"] == {
        "kind": "google_doc",
        "file": "doc-picked",
        "revision": "r1",
        "change": "Add the Q3 goals",
    }
    assert approval["guard"] == "r1"
    assert "Edit document" in approval["preview"] and "Add the Q3 goals" in approval["preview"]
    record = env.tasks.conversation(task["id"])["approvals"]["call_edit"]
    assert record["card"] == approval["card"] and record["guard"] == "r1"
    assert record["id"] == approval["id"]


def test_yes_runs_with_the_stored_guard(env, docs):  # noqa: F811
    model = ScriptedModel(assess(), edit("doc-picked"), finish("Added the goals."))
    task = env.task()
    assert run_task(task, env.deps(model), WORKER) == "awaiting_approval"
    env.tasks.decide(env.tasks.pending_approval(task["id"])["id"], env.user, True)

    assert run_task(env.tasks.lease(WORKER), env.deps(model), WORKER) == "completed"

    assert docs.runs == [({"file": "doc-picked", "text": "Add the Q3 goals"}, "r1")]
    assert docs.proposals == ["r1"]
    [step] = env.tasks.steps(task["id"])
    assert step["state"] == "done" and step["card"]["file"] == "doc-picked"


def test_file_changed_after_the_card_asks_again_and_never_writes(env, docs):  # noqa: F811
    model = ScriptedModel(
        assess(), edit("doc-picked", call_id="call_edit"), finish("Added the goals.")
    )
    task = env.task()
    assert run_task(task, env.deps(model), WORKER) == "awaiting_approval"
    first = env.tasks.pending_approval(task["id"])
    docs.revision["doc-picked"] = "r2"  # someone edited the doc in Google meanwhile
    env.tasks.decide(first["id"], env.user, True)

    assert run_task(env.tasks.lease(WORKER), env.deps(model), WORKER) == "awaiting_approval"

    assert docs.runs == []
    second = env.tasks.pending_approval(task["id"])
    assert second["id"] != first["id"] and second["state"] == "pending"
    assert second["card"]["revision"] == "r2" and second["guard"] == "r2"
    assert "Add the Q3 goals" in second["preview"]
    assert env.tasks.approval(first["id"])["state"] == "approved"
    assert not [s for s in env.tasks.steps(task["id"]) if s["state"] == "done"]
    record = env.tasks.conversation(task["id"])["approvals"]["call_edit"]
    assert record["id"] == second["id"] and record["guard"] == "r2"
    assert len(model.calls) == 2  # the model was not asked about the call again

    env.tasks.decide(second["id"], env.user, True)
    assert run_task(env.tasks.lease(WORKER), env.deps(model), WORKER) == "completed"
    assert docs.runs == [({"file": "doc-picked", "text": "Add the Q3 goals"}, "r2")]
    assert [s["state"] for s in env.tasks.steps(task["id"])].count("done") == 1
    outputs = tool_outputs(model.calls[2])
    assert [o["call_id"] for o in outputs] == ["call_edit"]
    assert "Done and confirmed" in outputs[0]["output"]


def test_declined_second_card_after_a_stale_yes_never_writes(env, docs):  # noqa: F811
    model = ScriptedModel(assess(), edit("doc-picked"), finish("Nothing was changed."))
    task = env.task()
    assert run_task(task, env.deps(model), WORKER) == "awaiting_approval"
    docs.revision["doc-picked"] = "r2"
    env.tasks.decide(env.tasks.pending_approval(task["id"])["id"], env.user, True)
    assert run_task(env.tasks.lease(WORKER), env.deps(model), WORKER) == "awaiting_approval"
    env.tasks.decide(env.tasks.pending_approval(task["id"])["id"], env.user, False)

    assert run_task(env.tasks.lease(WORKER), env.deps(model), WORKER) == "completed"
    assert docs.runs == []
    assert "declined" in tool_outputs(model.calls[2])[0]["output"]


@pytest.mark.parametrize("junk", ["LOW", "", None, "read", 1])
def test_risk_for_junk_asks(env, docs, junk):  # noqa: F811
    docs.risk = junk
    model = ScriptedModel(assess(), edit("doc-created"))
    task = env.task()

    assert run_task(task, env.deps(model), WORKER) == "awaiting_approval"
    assert docs.runs == []
    assert env.tasks.pending_approval(task["id"])["card"]["file"] == "doc-created"


def test_risk_for_overrides_the_static_risk_even_when_low(env, docs):  # noqa: F811
    # The fake tool's static risk is consequential; risk_for says low for a created file.
    model = ScriptedModel(assess(), edit("doc-created"), finish("Done."))
    assert run_task(env.task(), env.deps(model), WORKER) == "completed"
    assert len(docs.runs) == 1


def test_ask_before_every_write_still_asks_for_a_low_risk_edit(env, docs):  # noqa: F811
    profiles = ProfileStore(env.store)
    profiles.put(env.workspace, env.dot, "admin", "", "ask_writes")
    model = ScriptedModel(assess(), edit("doc-created"))
    task = env.task()

    assert run_task(task, env.deps(model, bud_profiles=profiles), WORKER) == "awaiting_approval"
    assert docs.runs == []
    assert "Add the Q3 goals" in env.tasks.pending_approval(task["id"])["preview"]


def test_a_refused_proposal_ends_the_call_cleanly(env, docs):  # noqa: F811
    docs.refuse = "This change is too large to show for approval."
    model = ScriptedModel(assess(), edit("doc-picked"), finish("The change was too large."))
    task = env.task()

    assert run_task(task, env.deps(model), WORKER) == "completed"
    assert docs.runs == []
    assert env.tasks.pending_approval(task["id"]) is None
    output = tool_outputs(model.calls[2])[0]["output"]
    assert output == "This action failed: This change is too large to show for approval."


def test_a_refused_proposal_after_a_stale_yes_ends_the_call(env, docs):  # noqa: F811
    model = ScriptedModel(assess(), edit("doc-picked"), finish("The file was removed."))
    task = env.task()
    assert run_task(task, env.deps(model), WORKER) == "awaiting_approval"
    docs.revision["doc-picked"] = "r2"
    docs.refuse = "That file isn't shared with Aedrova. Add it from Google first."
    env.tasks.decide(env.tasks.pending_approval(task["id"])["id"], env.user, True)

    assert run_task(env.tasks.lease(WORKER), env.deps(model), WORKER) == "completed"
    assert docs.runs == []
    assert env.tasks.pending_approval(task["id"]) is None
    assert "isn't shared with Aedrova" in tool_outputs(model.calls[2])[0]["output"]


def test_a_card_with_a_credential_is_refused_like_other_task_data(env, docs):  # noqa: F811
    docs.card_extra = {"note": SECRET}
    model = ScriptedModel(assess(), edit("doc-picked"), finish("Could not show the change."))
    task = env.task()

    assert run_task(task, env.deps(model), WORKER) == "completed"
    assert docs.runs == []
    assert env.tasks.pending_approval(task["id"]) is None
    assert "credentials" in tool_outputs(model.calls[2])[0]["output"]


def test_store_refuses_credential_cards(env):  # noqa: F811
    task = env.task()
    env.tasks.transition(task["id"], "running", worker_id=WORKER)
    with pytest.raises(Denied):
        env.tasks.request_approval(
            task["id"], 1, "Edit", worker_id=WORKER, card={"x": SECRET}, guard="r1"
        )
    step = env.tasks.start_step(task["id"], "google_docs.test_edit", {}, worker_id=WORKER)
    with pytest.raises(Denied):
        env.tasks.finish_step(step["id"], "done", card={"x": SECRET}, worker_id=WORKER)
    assert env.tasks.steps(task["id"])[0]["state"] == "started"


def crashed_edit(env, docs, find):  # noqa: F811
    """A created-file edit whose run stopped before its step was settled, then resumed with
    ``find`` answering for the open step."""
    model = ScriptedModel(assess(), edit("doc-created"), finish("Checked the edit."))
    task = env.task()
    real_finish, crashes = env.tasks.finish_step, []

    def crash_once(*args, **kwargs):
        if not crashes:
            crashes.append(1)
            raise Crash()
        return real_finish(*args, **kwargs)

    env.tasks.finish_step = crash_once
    with pytest.raises(Crash):
        run_task(task, env.deps(model), WORKER)
    docs.find = find
    env.toolset.available[-1] = (registry.register(docs_tool(docs)), ROW)
    assert run_task(env.tasks.get(task["id"]), env.deps(model), WORKER) == "completed"
    [step] = env.tasks.steps(task["id"])
    return step, tool_outputs(model.calls[2])[0]["output"]


def _raises(error):
    def find(client, token, resource, key, input=None):
        raise error

    return find


@pytest.mark.parametrize("error", [Uncertain("unclear"), Denied("Google is unavailable.")])
def test_resume_whose_find_cannot_tell_is_never_reported_not_made(env, docs, error):  # noqa: F811
    step, output = crashed_edit(env, docs, _raises(error))
    assert step["state"] == "failed" and step["summary"] == NOT_CONFIRMED
    assert "did not complete" not in output


def test_resume_whose_find_proves_nothing_was_made_says_it_did_not_complete(env, docs):  # noqa: F811
    step, output = crashed_edit(env, docs, lambda *a, **k: None)
    assert step["state"] == "failed" and step["summary"] == NOT_COMPLETED
    assert "did not complete" in output
