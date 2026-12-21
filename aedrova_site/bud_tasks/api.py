"""HTTP API for Bud tasks, approvals and the shared activity log.

The desktop app assigns tasks and decides approvals here; the desktop main agent records its
builds in the activity log. Responses never include the worker's saved conversation, step
inputs, leases or billing details. ``reply_to`` (the chat question a task answers) is shown so
the app can find the task again for a question after the chat was closed. While
``bud_tasks_enabled`` is off every route except ``/api/buds/features``
answers exactly like a route that does not exist.
"""

import json
import logging
from types import SimpleNamespace
from typing import Annotated, Literal
from urllib.parse import urlencode
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from aedrova_site.bud_tasks import channel
from aedrova_site.bud_tasks.activity import Activity
from aedrova_site.bud_tasks.authority import APPROVER_ROLES, Authority
from aedrova_site.bud_tasks.store import TaskStore
from aedrova_site.credential_patterns import credential_rules
from aedrova_site.store import Denied

TASK_FIELDS = (
    "id",
    "workspace",
    "dot",
    "assigned_by",
    "parent_id",
    "title",
    "request",
    "state",
    "plan",
    "result",
    "error",
    "origin",
    "reply_to",
    "channel",
    "thread",
    "fit",
    "topic",
    "handoff",
    "created",
    "updated",
)
STEP_FIELDS = ("seq", "tool", "state", "summary", "external_ref", "card")
APPROVAL_FIELDS = ("id", "step", "preview", "state", "created", "card")
CHILD_FIELDS = ("id", "dot", "title", "state")
HANDOFF_GONE = "That Bud is no longer in this workspace."
HANDOFF_UNCHECKED = "Could not check this Bud right now."
log = logging.getLogger(__name__)
ACTIVITY_FIELDS = (
    "id",
    "actor_kind",
    "actor",
    "kind",
    "task",
    "summary",
    "details",
    "refs",
    "visible_to",
    "created",
)
TITLE_LIMIT = 120


class TaskBody(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: UUID
    dot: UUID
    request: str = Field(min_length=1, max_length=4000)
    title: str | None = Field(default=None, max_length=TITLE_LIMIT)
    question: UUID


class ChannelTaskBody(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: UUID
    dot: UUID
    message: UUID  # the mention's messages.id: the server reads it itself
    avatar: dict = Field(default_factory=dict)


AVATAR_LIMIT = 1024


class DecisionBody(BaseModel):
    model_config = {"extra": "forbid"}
    approve: bool = Field(strict=True)


class ActivityBody(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: UUID
    kind: Literal["build_started", "build_completed", "build_failed"]
    summary: str = Field(min_length=1, max_length=500)
    refs: list[Annotated[str, Field(max_length=300)]] = Field(default_factory=list, max_length=20)
    visible_to: str = Field(default="workspace", max_length=80)


def _pick(row, fields):
    return {key: row.get(key) for key in fields} if row else None


def _conflict(error):
    return JSONResponse({"error": str(error)}, status_code=409)


class _Team:
    """The workspace's Bud names, fetched from the backend at most once per request.

    A failed fetch fails closed: no names, and ``failed`` set so hand-offs are not shown."""

    def __init__(self, authority, workspace):
        self.authority, self.workspace, self.names, self.failed = authority, workspace, None, False

    def name(self, bud):
        if self.names is None:
            try:
                self.names = {b["id"]: b["name"] for b in self.authority.team(self.workspace)}
            except Exception as error:
                log.warning("Bud team lookup failed: %s", type(error).__name__)
                self.names, self.failed = {}, True
        return self.names.get(str(bud))

    def has(self, bud):
        self.name(bud)
        return str(bud) in self.names


def _task_view(task, team):
    """Public task fields; a hand-off to a Bud no longer in the workspace loses its target."""
    # A stored hand-off that is not an object (malformed) is returned as null, never raw.
    view = _pick(task, TASK_FIELDS)
    handoff = view.get("handoff")
    if isinstance(handoff, dict):
        handoff = {key: handoff.get(key) for key in ("target", "request", "context")}
        target = handoff["target"]
        if target != "main":
            if target is not None and team.has(target):
                view["handoff_name"] = team.name(target)
            else:
                handoff["target"] = None
                view["handoff_note"] = HANDOFF_UNCHECKED if team.failed else HANDOFF_GONE
        view["handoff"] = handoff
    elif handoff is not None:
        view["handoff"] = None
    return view


def _title(body):
    if body.title and body.title.strip():
        return body.title.strip()
    first = next((line.strip() for line in body.request.splitlines() if line.strip()), "")
    return (first or "Bud task")[:TITLE_LIMIT]


def install(app, config, store, identity, auth):
    service = SimpleNamespace(
        tasks=TaskStore(store), activity=Activity(store), authority=Authority(store)
    )
    app.state.bud_tasks = service
    service.tasks.moved.append(channel.publisher(service))

    def signed_in(request, *, change=False):
        """The caller's token; anonymous callers are refused before the flag is consulted."""
        token = auth(request, change=change)
        if not config.bud_tasks_enabled:
            raise HTTPException(404)
        return token

    def is_admin(workspace, user):
        return service.authority.role(workspace, user) in APPROVER_ROLES

    def visible_task(token, task_id):
        """The task and caller id, or 404 when the caller may not see it."""
        try:
            task = service.tasks.get(str(task_id))
        except LookupError:
            raise HTTPException(404) from None
        user = identity.require(token, task["workspace"])["id"]
        owner = task["assigned_by"]
        if task["parent_id"] is not None:  # a delegated part follows its parent's visibility
            try:
                owner = service.tasks.get(task["parent_id"])["assigned_by"]
            except LookupError:
                raise HTTPException(404) from None
        if owner != user and not is_admin(task["workspace"], user):
            raise HTTPException(404)
        if not may_see_channel_task(task, user):
            raise HTTPException(404)
        return task, user

    def may_see_channel_task(task, user):
        """False for an admin who cannot read the channel a channel task was asked in. The
        person who asked, and every other kind of task, are unaffected."""
        root = task
        if task["parent_id"] is not None:
            try:
                root = service.tasks.get(task["parent_id"])
            except LookupError:
                return False
        if root["origin"] != "channel" or root["assigned_by"] == user:
            return True
        try:
            access = service.authority.channel_access(root["workspace"], user, root["reply_to"])
        except Exception as error:  # fail closed: a failed check shows nothing
            log.warning("Channel access check failed: %s", type(error).__name__)
            return False
        return bool(access and access["readable"])

    def detail(task_id):
        task = service.tasks.get(task_id)
        team = _Team(service.authority, task["workspace"])
        children = service.tasks.children(task_id)
        approval = _pick(service.tasks.pending_approval(task_id), APPROVAL_FIELDS)
        if approval is None:
            approval = part_approval(children, team)
        view = _task_view(task, team)
        if task["state"] == "waiting_for_app":
            view["device_online"] = service.devices.online(task["assigned_by"], task["workspace"])
        return {
            "task": view,
            "children": [
                {**_pick(child, CHILD_FIELDS), "name": team.name(child["dot"])}
                for child in children
            ],
            "steps": [_pick(step, STEP_FIELDS) for step in service.tasks.steps(task_id)],
            "approval": approval,
        }

    def part_approval(children, team):
        """A waiting parent shows its first part's pending approval, with that part's id and
        Bud name, so the person can decide it from the task they assigned."""
        for child in children:
            if child["state"] != "awaiting_approval":
                continue
            pending = service.tasks.pending_approval(child["id"])
            if pending is not None:
                return {
                    **_pick(pending, APPROVAL_FIELDS),
                    "task": child["id"],
                    "name": team.name(child["dot"]),
                }
        return None

    from aedrova_site.bud_tasks import monitor_api

    monitor_api.install(app, service, store, identity, signed_in, is_admin)

    from aedrova_site.bud_tasks import device_api, profile_api

    device_api.install(app, service, store, identity, signed_in)
    profile_api.install(app, service, store, identity, signed_in)

    from aedrova_site.bud_tasks import calls

    calls.install(app, config, identity, auth)

    @app.get("/api/buds/features")
    def features(request: Request):
        identity.user(auth(request))
        return {
            "tasks": bool(config.bud_tasks_enabled),
            "google_docs": bool(config.google_docs_enabled),
            "channel_tasks": bool(config.bud_tasks_enabled and config.bud_channel_tasks),
        }

    @app.post("/api/buds/tasks")
    def assign(request: Request, body: TaskBody):
        return assign_task(request, body)

    @app.post("/api/buds/tasks/delegate")
    def delegate(request: Request, body: TaskBody):
        return assign_task(request, body, delegated=True)

    def assign_task(request, body, *, delegated=False):
        token = signed_in(request, change=True)
        workspace, dot = str(body.workspace), str(body.dot)
        user = identity.require(token, workspace)["id"]
        store.rate_limit("bud-tasks:" + user, limit=30, seconds=3600)
        if credential_rules(body.request.encode()) or (
            body.title and credential_rules(body.title.encode())
        ):
            raise Denied("Remove any credentials from the task before sending it.")
        service.authority.check(workspace, user, dot)
        context = identity.billing_context(token, workspace)
        if delegated:
            # Use the assigner's JWT so the same private conversation policy applies.
            identity.request(
                "/rest/v1/rpc/append_bud_message",
                token,
                method="POST",
                data={"p_id": str(body.question), "p_bud": dot, "p_body": body.request},
            )
        # One task per question: a retry returns the open (or answered) task, see
        # TaskStore.create_for_question.
        task, created = service.tasks.create_for_question(
            workspace,
            dot,
            user,
            body.request,
            title=_title(body),
            billing_workspace=context["billing_workspace"],
            reply_to=str(body.question),
            retry_failed=not delegated,
        )
        if not created:
            return {"task": _task_view(task, _Team(service.authority, workspace))}
        service.activity.record(
            workspace,
            "person",
            user,
            "task_assigned",
            task["title"],
            task=task["id"],
            visible_to="user:" + user,
        )
        return {"task": _task_view(task, _Team(service.authority, workspace))}

    @app.post("/api/buds/tasks/channel")
    def assign_channel(request: Request, body: ChannelTaskBody):
        token = signed_in(request, change=True)
        if not config.bud_channel_tasks:
            raise HTTPException(404)
        workspace, dot, message = str(body.workspace), str(body.dot), str(body.message)
        user = identity.require(token, workspace)["id"]
        store.rate_limit("bud-tasks:" + user, limit=30, seconds=3600)
        bud = service.authority.check(workspace, user, dot)
        access = service.authority.channel_access(workspace, user, message)
        if access is None:
            return _conflict(channel.STILL_SENDING)
        if access["unsent"]:
            raise Denied("This message was removed, so there is nothing to do.")
        if str(access["sender"]) != user:
            raise Denied("Only the person who wrote this message can ask for work with it.")
        if not access["readable"]:
            raise Denied("You can no longer read this conversation.")
        row = channel.mention(identity, token, message)
        if row is None:
            return _conflict(channel.STILL_SENDING)
        text = channel.request_text(row["body"], bud.get("name") or "")
        if not text:
            raise Denied("Say what you want done after the @name.")
        if len(text) > channel.REQUEST_LIMIT:
            raise Denied("That message is too long for a task. Keep it under 4,000 characters.")
        if credential_rules(text.encode()):
            raise Denied("Remove any credentials from the task before sending it.")
        if len(json.dumps(body.avatar).encode()) > AVATAR_LIMIT:
            raise Denied("That Bud's picture settings are too large.")
        context = identity.billing_context(token, workspace)
        first = next((line.strip() for line in text.splitlines() if line.strip()), "Bud task")
        task, created = service.tasks.create_for_question(
            workspace,
            dot,
            user,
            text,
            title=first[:TITLE_LIMIT],
            billing_workspace=context["billing_workspace"],
            reply_to=message,
            channel={
                "channel": access["channel"],
                "thread": access.get("thread"),
                "avatar": body.avatar,
                "background": channel.background(identity, token, row, user),
            },
        )
        team = _Team(service.authority, workspace)
        if created:
            channel.announce(service, task, "queued")
            service.activity.record(
                workspace,
                "person",
                user,
                "task_assigned",
                task["title"],
                task=task["id"],
                visible_to="channel:" + str(access["channel"]),
            )
        return {"task": _task_view(task, team)}

    @app.get("/api/buds/tasks")
    def listing(request: Request, workspace: UUID, dot: UUID | None = None):
        token = signed_in(request)
        workspace = str(workspace)
        user = identity.require(token, workspace)["id"]
        rows = service.tasks.listing(
            workspace,
            user,
            dot=str(dot) if dot else None,
            everyone=is_admin(workspace, user),
            top_level=True,
        )
        team = _Team(service.authority, workspace)
        return {"items": [_task_view(row, team) for row in rows if may_see_channel_task(row, user)]}

    @app.get("/api/buds/tasks/{task_id}")
    def read(request: Request, task_id: UUID):
        task, _ = visible_task(signed_in(request), task_id)
        return detail(task["id"])

    @app.post("/api/buds/tasks/{task_id}/cancel")
    def cancel(request: Request, task_id: UUID):
        task, user = visible_task(signed_in(request, change=True), task_id)
        try:
            service.tasks.cancel(task["id"], user, is_admin=task["assigned_by"] != user)
        except ValueError:
            return _conflict("This task has already finished.")
        return detail(task["id"])

    @app.post("/api/buds/approvals/{approval_id}")
    def decide(request: Request, approval_id: UUID, body: DecisionBody):
        token = signed_in(request, change=True)
        approval = service.tasks.approval(str(approval_id))
        if approval is None:
            raise HTTPException(404)
        task = service.tasks.get(approval["task"])
        user = identity.require(token, task["workspace"])["id"]
        # A delegated part carries its parent's assigner, so the same people decide its steps.
        if not service.authority.can_approve(task["workspace"], user, task["assigned_by"]):
            raise Denied("Only the person who assigned this task or a workspace admin can decide.")
        if not may_see_channel_task(task, user):
            raise HTTPException(404)
        try:
            service.tasks.decide(approval["id"], user, body.approve)
        except ValueError:
            return _conflict("This approval was already decided.")
        return detail(task["id"])

    def readable_channels(token, workspace):
        rows = identity.request(
            "/rest/v1/channels?" + urlencode({"workspace_id": "eq." + workspace, "select": "id"}),
            token,
        )
        return [row["id"] for row in rows or () if isinstance(row, dict) and row.get("id")]

    @app.get("/api/activity")
    def activity(
        request: Request, workspace: UUID, q: str | None = None, actor: UUID | None = None
    ):
        token = signed_in(request)
        workspace = str(workspace)
        user = identity.require(token, workspace)["id"]
        channels = readable_channels(token, workspace)
        query = (q or "").strip()[:200]
        rows = (
            service.activity.search(
                workspace, user, query, limit=20, channels=channels, actor=actor
            )
            if query
            else service.activity.recent(workspace, user, limit=50, channels=channels, actor=actor)
        )
        return {"items": [_pick(row, ACTIVITY_FIELDS) for row in rows]}

    @app.post("/api/activity")
    def record(request: Request, body: ActivityBody):
        token = signed_in(request, change=True)
        workspace = str(body.workspace)
        user = identity.require(token, workspace)["id"]
        if body.visible_to not in ("workspace", "user:" + user):
            raise Denied("Share build activity with the workspace or keep it private to you.")
        store.rate_limit("bud-activity:" + user, limit=120, seconds=3600)
        if not body.summary.strip():
            raise Denied("Add a short summary of the build.")
        entry = service.activity.record(
            workspace,
            "main",
            user,
            body.kind,
            body.summary,
            refs=body.refs,
            visible_to=body.visible_to,
        )
        return {"entry": _pick(entry, ACTIVITY_FIELDS)}
