"""HTTP API for the device channel: the person's desktop app runs their Bud tasks' browser steps.

The app sends a heartbeat every 30 seconds and asks for a step every 3 seconds while idle. A
caller only ever sees and finishes steps of tasks they assigned. Like the task routes, every
route answers like an unknown route while ``bud_tasks_enabled`` is off. Step arguments and
results are never logged.
"""

import logging
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from aedrova_site.bud_tasks import profiles
from aedrova_site.bud_tasks.device import DESKTOP_LEASE, RESULT_LIMIT, DeviceStore
from aedrova_site.store import Denied

DEVICE_PATTERN = r"^[A-Za-z0-9_-]{8,64}$"
TITLE_LIMIT = 120
# Per minute. Each device: a heartbeat every 30 s and a claim every 3 s, with room for retries.
HEARTBEAT_LIMIT = 4  # per device
HEARTBEATS_PER_PERSON = 12  # across a person's devices, so new device ids cannot dodge it
CLAIM_LIMIT = 30  # per device
CLAIMS_PER_PERSON = 60
RESULT_LIMIT_PER_MINUTE = 60  # per person
log = logging.getLogger(__name__)


class DeviceBody(BaseModel):
    model_config = {"extra": "forbid"}
    device_id: str = Field(pattern=DEVICE_PATTERN)
    workspace: UUID | None = None  # the workspace open in the app


class ClaimBody(DeviceBody):
    pass


class ResultBody(BaseModel):
    model_config = {"extra": "forbid"}
    device_id: str = Field(pattern=DEVICE_PATTERN)
    ok: bool = Field(strict=True)
    result: str = Field(max_length=RESULT_LIMIT)


def install(app, service, store, identity, signed_in):
    """Add the device routes; ``service`` is the Bud task service (tasks, ...)."""
    service.devices = DeviceStore(store)
    service.devices.attach(service.tasks)

    def caller(request):
        return identity.user(signed_in(request, change=True))["id"]

    def limit(key, count):
        store.rate_limit(key, limit=count, seconds=60)

    def member_workspaces(user, scope):
        """Workspaces with open steps where ``user`` is still a member. A person who left a
        workspace has their steps there expired; when membership cannot be checked, that
        workspace's steps are left alone and none are handed out."""
        allowed = []
        for workspace in service.devices.open_workspaces(user, scope):
            try:
                role = service.authority.role(workspace, user)
            except Exception as error:
                log.warning("Bud device membership check failed: %s", type(error).__name__)
                continue
            if role is None:
                service.devices.expire_for(user, workspace)
            else:
                allowed.append(workspace)
        return allowed

    def task_title(step, user):
        try:
            task = service.tasks.get(step["task"])
        except LookupError:
            return "Bud task"
        if task["assigned_by"] != user:  # never another person's task details
            return "Bud task"
        return profiles.clean(task["title"], TITLE_LIMIT) or "Bud task"

    @app.post("/api/buds/device/heartbeat")
    def heartbeat(request: Request, body: DeviceBody):
        user = caller(request)
        limit(f"bud-device-beat:{user}:{body.device_id}", HEARTBEAT_LIMIT)
        limit("bud-device-beats:" + user, HEARTBEATS_PER_PERSON)
        workspace = str(body.workspace) if body.workspace else None
        if workspace is not None:
            try:
                role = service.authority.role(workspace, user)
            except Exception as error:  # not recorded; the app tries again on its next beat
                log.warning("Bud device membership check failed: %s", type(error).__name__)
                raise HTTPException(503) from None
            if role is None:  # not recorded: this app cannot run steps there
                raise HTTPException(403)
        service.devices.beat(user, body.device_id, workspace)
        return {"ok": True}

    @app.post("/api/buds/device/claim")
    def claim(request: Request, body: ClaimBody):
        user = caller(request)
        limit(f"bud-device-claim:{user}:{body.device_id}", CLAIM_LIMIT)
        limit("bud-device-claims:" + user, CLAIMS_PER_PERSON)
        scope = str(body.workspace) if body.workspace else None
        allowed = member_workspaces(user, scope)
        if not allowed:
            return {"step": None}
        timing = {"lease": DESKTOP_LEASE, "min_lease": DESKTOP_LEASE} if scope else {}
        step = service.devices.claim(user, body.device_id, workspaces=allowed, **timing)
        if step is None:
            return {"step": None}
        return {
            "step": {
                "id": step["id"],
                "action": step["action"],
                "args": step["args"],
                "task_title": task_title(step, user),
                **({"task_id": step["task"], "workspace": step["workspace"]} if scope else {}),
            }
        }

    @app.post("/api/buds/device/steps/{step_id}/result")
    def result(request: Request, step_id: UUID, body: ResultBody):
        user = caller(request)
        limit("bud-device-result:" + user, RESULT_LIMIT_PER_MINUTE)
        try:
            service.devices.finish(str(step_id), user, body.device_id, body.result, body.ok)
        except LookupError:
            raise HTTPException(404) from None
        except Denied as error:
            return JSONResponse({"error": str(error)}, status_code=409)
        return {"ok": True}
