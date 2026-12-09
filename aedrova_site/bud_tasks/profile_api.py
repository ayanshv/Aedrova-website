"""Current workspace members may read a Bud's profile. Only owners and admins may edit it."""

from typing import Literal
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from aedrova_site.bud_tasks.authority import APPROVER_ROLES
from aedrova_site.bud_tasks.profile_store import ProfileStore
from aedrova_site.store import Denied

PROFILE_FIELDS = ("workspace", "dot", "responsibilities", "style")


class ProfileBody(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: UUID
    dot: UUID
    responsibilities: str = Field(max_length=600)
    style: Literal["ask_consequential", "ask_writes"]


def _view(profile, can_edit):
    return {"profile": {key: profile[key] for key in PROFILE_FIELDS}, "can_edit": can_edit}


def install(app, service, store, identity, signed_in):
    service.profiles = ProfileStore(store)

    def access(token, workspace, dot):
        user = identity.user(token)["id"]
        role = service.authority.role(workspace, user)
        if role is None or not any(bud["id"] == dot for bud in service.authority.team(workspace)):
            raise HTTPException(404)
        return user, role in APPROVER_ROLES

    @app.get("/api/buds/profile")
    def profile(request: Request, workspace: UUID, dot: UUID):
        workspace, dot = str(workspace), str(dot)
        _, can_edit = access(signed_in(request), workspace, dot)
        return _view(service.profiles.get(workspace, dot), can_edit)

    @app.put("/api/buds/profile")
    def save_profile(request: Request, body: ProfileBody):
        workspace, dot = str(body.workspace), str(body.dot)
        user, can_edit = access(signed_in(request, change=True), workspace, dot)
        if not can_edit:
            raise Denied("Only workspace owners and admins can edit this Bud’s profile.")
        store.rate_limit("bud-profile:" + user, limit=30, seconds=3600)
        try:
            saved = service.profiles.put(workspace, dot, user, body.responsibilities, body.style)
        except ValueError:
            return JSONResponse(
                {"error": "Check the responsibilities and working style."}, status_code=422
            )
        return _view(saved, can_edit)
