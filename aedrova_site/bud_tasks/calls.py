"""Calling a personal Bud into a workspace channel.

Only the Bud's owner may call it. The rule lives in the database functions (migration
``202612200001_personal_bud_calls.sql``), which run as the signed-in person: this module
passes the caller's own token and never a service key, so a modified app cannot get past it.
The draft is private to the owner until the owner posts it.
"""

import logging
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from aedrova_site.credential_patterns import credential_rules

log = logging.getLogger(__name__)

# SQLSTATE raised by the functions -> HTTP status. Their messages are written for people.
STATUS = {
    "BC403": 403,  # the caller is not the Bud's owner
    "42501": 403,  # not a member, a guest, or cannot read the channel
    "P0002": 404,  # not found (also what a non-owner sees for someone else's call)
    "55000": 409,  # the call is not in a state that allows this
    "23505": 409,  # the id was already used for a different call
    "22023": 422,  # invalid input
    "54000": 429,  # too many calls
}
GENERIC = "Your Bud could not be called. Try again shortly."
NO_CREDENTIALS = "Remove any credentials from the request before sending it."


class CallRefused(Exception):
    def __init__(self, message, status):
        super().__init__(message)
        self.message, self.status = message, status


def supabase_rpc(identity):
    """Call ``public.<name>`` as the person who owns ``token`` (their row-level rules apply)."""

    def rpc(name, token, data):
        config = identity.config
        try:
            response = identity.client.request(
                "POST",
                f"{config.supabase_url}/rest/v1/rpc/{name}",
                headers={"apikey": config.supabase_key, "Authorization": "Bearer " + token},
                json=data,
            )
        except httpx.HTTPError as error:
            raise CallRefused(GENERIC, 503) from error
        if response.is_success:
            return response.json()
        try:
            payload = response.json()
        except ValueError:
            payload = {}
        code = payload.get("code") if isinstance(payload, dict) else None
        if code in STATUS:
            raise CallRefused(str(payload.get("message") or GENERIC), STATUS[code])
        log.warning("Bud call %s failed with status %s", name, response.status_code)
        raise CallRefused(GENERIC, 502)

    return rpc


class CallBody(BaseModel):
    model_config = {"extra": "forbid"}
    id: UUID  # chosen by the app, so a retry returns the same call
    workspace: UUID
    channel: UUID
    bud: UUID  # the personal Bud's id, never a user id
    prompt: str = Field(min_length=1, max_length=4000)


class DraftBody(BaseModel):
    model_config = {"extra": "forbid"}
    draft: Annotated[str, Field(min_length=1, max_length=8000)] | None = None
    error: Annotated[str, Field(min_length=1, max_length=300)] | None = None


class MentionBody(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: UUID
    bud: UUID


def install(app, config, identity, auth, *, rpc=None):
    app.state.bud_calls_rpc = rpc or supabase_rpc(identity)

    def signed_in(request, *, change=False):
        token = auth(request, change=change)  # anonymous callers are refused first
        if not config.personal_bud_calls:
            raise HTTPException(404)
        return token

    def run(name, token, data):
        try:
            return {"call": app.state.bud_calls_rpc(name, token, data)}
        except CallRefused as refused:
            return JSONResponse({"error": refused.message}, status_code=refused.status)

    @app.post("/api/buds/calls")
    def create_call(request: Request, body: CallBody):
        token = signed_in(request, change=True)
        if credential_rules(body.prompt.encode()):
            return JSONResponse({"error": NO_CREDENTIALS}, status_code=422)
        return run(
            "create_bud_call",
            token,
            {
                "p_id": str(body.id),
                "p_workspace": str(body.workspace),
                "p_channel": str(body.channel),
                "p_bud": str(body.bud),
                "p_prompt": body.prompt,
            },
        )

    @app.post("/api/buds/calls/mention")
    def mention(request: Request, body: MentionBody):
        """Whether a mention of this personal Bud may start work for the person who wrote it.
        When it may not, ``notice`` is the plain line to show in the channel; no job starts."""
        token = signed_in(request, change=True)
        try:
            found = app.state.bud_calls_rpc(
                "bud_mention_check",
                token,
                {"p_workspace": str(body.workspace), "p_bud": str(body.bud)},
            )
        except CallRefused as refused:
            return JSONResponse({"error": refused.message}, status_code=refused.status)
        keys = ("bud", "allowed", "owner_name", "notice")
        return {"mention": {key: found[key] for key in keys if key in found}}

    @app.get("/api/buds/calls/{call_id}")
    def read_call(request: Request, call_id: UUID):
        return run("bud_call", signed_in(request), {"p_id": str(call_id)})

    @app.post("/api/buds/calls/{call_id}/draft")
    def save_draft(request: Request, call_id: UUID, body: DraftBody):
        token = signed_in(request, change=True)
        if (body.draft is None) == (body.error is None):
            return JSONResponse({"error": "Send either a draft or an error."}, status_code=422)
        if body.draft is not None and credential_rules(body.draft.encode()):
            return JSONResponse({"error": NO_CREDENTIALS}, status_code=422)
        return run(
            "set_bud_call_draft",
            token,
            {"p_id": str(call_id), "p_draft": body.draft, "p_error": body.error},
        )

    @app.post("/api/buds/calls/{call_id}/post")
    def post_call(request: Request, call_id: UUID):
        return run("post_bud_call", signed_in(request, change=True), {"p_id": str(call_id)})

    @app.post("/api/buds/calls/{call_id}/discard")
    def discard_call(request: Request, call_id: UUID):
        return run("discard_bud_call", signed_in(request, change=True), {"p_id": str(call_id)})
