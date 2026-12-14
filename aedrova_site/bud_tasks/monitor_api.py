"""HTTP API for Bud daily updates (monitors), used by the desktop's daily update dialog.

Only the person who set up a daily update, or a workspace owner or admin, sees or changes it;
anyone else gets 404. Sources are checked against the creator's current connections for the
Bud, and each response says whether each source can be read in the background, with the plain
fix when it cannot. "Run it now" creates the same task a scheduled run does, under its own run
key, without claiming or moving the day's scheduled run. Like the task routes, every route
answers like an unknown route while ``bud_tasks_enabled`` is off.
"""

import time
from typing import Annotated
from uuid import UUID

from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from aedrova_site import bud_tools
from aedrova_site.bud_providers import CATALOG
from aedrova_site.bud_tasks import profiles, schedule
from aedrova_site.bud_tasks.api import _task_view, _Team
from aedrova_site.bud_tasks.authority import NOT_MEMBER
from aedrova_site.bud_tasks.monitors import (
    ADMIN_STOP_ONLY,
    GOALS_LIMIT,
    MAX_SOURCES,
    PROVIDER_LIMIT,
    RESOURCE_LIMIT,
    MonitorExists,
    _refuse_credentials,
    _sources,
)
from aedrova_site.bud_tasks.scheduler import create_task, request_text
from aedrova_site.credential_patterns import credential_rules
from aedrova_site.store import Denied

ALREADY = "This Bud already has a daily update. Edit it instead."
PAUSED = "This daily update is paused. Turn it back on before running it."
CREATOR_GONE = "The person who set this up is no longer a member."
UNCHECKED = "Could not check this Bud right now."
HAS_CREDENTIAL = "The goals look like they contain a credential. Remove it first."
CHANGE_LIMIT = 30  # creates, edits and deletes per person per hour
RUN_LIMIT = 3  # "Run it now" per hour, for each person and for each daily update
WORKSPACE_RUN_LIMIT = 20  # "Run it now" per workspace per hour


class SourceBody(BaseModel):
    model_config = {"extra": "forbid"}
    provider: str = Field(min_length=1, max_length=PROVIDER_LIMIT)
    resource: str = Field(min_length=1, max_length=RESOURCE_LIMIT)


Sources = Annotated[list[SourceBody], Field(max_length=MAX_SOURCES)]


class MonitorBody(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: UUID
    dot: UUID
    goals: str = Field(min_length=1, max_length=GOALS_LIMIT)
    sources: Sources
    local_time: str = Field(max_length=20)
    tz: str = Field(max_length=schedule.TZ_LIMIT)
    days: str = Field(max_length=20)


class MonitorPatch(BaseModel):
    model_config = {"extra": "forbid"}
    goals: str | None = Field(default=None, min_length=1, max_length=GOALS_LIMIT)
    sources: Sources | None = None
    local_time: str | None = Field(default=None, max_length=20)
    tz: str | None = Field(default=None, max_length=schedule.TZ_LIMIT)
    days: str | None = Field(default=None, max_length=20)
    enabled: bool | None = Field(default=None, strict=True)


def _invalid(error):
    return JSONResponse({"error": str(error)}, status_code=422)


def _iso(epoch):
    return schedule.as_utc(epoch).strftime("%Y-%m-%dT%H:%M:%SZ")


def _provider_name(provider):
    return CATALOG[provider][0] if provider in CATALOG else provider


def _label(source):
    return f"{_provider_name(source['provider'])} ({profiles.clean(source['resource'], 100)})"


def _source_state(toolset, provider, resource):
    """None when a background read tool can use this source, else (reason, fix)."""
    for tool, row in toolset.available:
        if tool.effect == "read" and tool.provider == provider and row["resource"] == resource:
            return None
    effects = {tool.name: tool.effect for tool in bud_tools.tools()}
    for blocked in toolset.blocked:
        if blocked["provider"] == provider and effects.get(blocked["name"], "read") == "read":
            return blocked["reason"], blocked["fix"]
    return "not connected", "Connect " + _provider_name(provider) + " in workspace apps"


def install(app, service, store, identity, signed_in, is_admin):
    """Add the monitor routes; ``service`` is the Bud task service (tasks, authority, ...)."""
    from aedrova_site.bud_tasks.monitors import MonitorStore

    service.monitors = MonitorStore(store)
    service.toolset = bud_tools.toolset

    def connections():
        return app.state.dots.connections

    class Availability:
        """Each (Bud, creator)'s background toolset, built at most once per request."""

        def __init__(self):
            self.found = {}

        def states(self, monitor):
            key = (monitor["workspace"], monitor["owner"], monitor["dot"])
            if key not in self.found:
                try:
                    bud = service.authority.check(*key)
                    # Readiness only: vendor tool lists are not fetched inside a web request.
                    self.found[key] = service.toolset(
                        connections(), bud, monitor["owner"], live=False
                    )
                except Denied as error:
                    self.found[key] = ("unavailable", str(error))
                except Exception:
                    self.found[key] = ("unavailable", UNCHECKED)
            found = self.found[key]
            return [
                found
                if isinstance(found, tuple)
                else _source_state(found, source["provider"], source["resource"])
                for source in monitor["sources"]
            ]

    def last_task_state(monitor):
        if not monitor.get("last_task"):
            return None
        try:
            return service.tasks.get(monitor["last_task"])["state"]
        except LookupError:
            return None

    def view(monitor, availability, caller):
        """The monitor as the caller sees it; `mine` is False for an admin viewing a teammate's."""
        sources = [
            {
                **source,
                "available": state is None,
                "reason": state[0] if state else None,
                "fix": state[1] if state else None,
            }
            for source, state in zip(monitor["sources"], availability.states(monitor), strict=True)
        ]
        active = monitor["enabled"] and not monitor["paused_reason"]
        return {
            "id": monitor["id"],
            "dot": monitor["dot"],
            "goals": monitor["goals"],
            "sources": sources,
            "days": monitor["days"],
            "local_time": monitor["local_time"],
            "tz": monitor["tz"],
            "enabled": monitor["enabled"],
            "next_run": _iso(monitor["next_run"]) if active else None,
            "last_status": monitor["last_status"],
            "last_task_state": last_task_state(monitor),
            "paused_reason": monitor["paused_reason"],
            "owner": monitor["owner"],
            "mine": monitor["owner"] == caller,
            "last_local_date": monitor["last_local_date"],
        }

    def check_sources(monitor, sources, earlier=()):
        """Refuse a newly chosen source the creator cannot read with this Bud right now."""
        new = [source for source in sources if source not in earlier]
        if not new:
            return
        states = Availability().states({**monitor, "sources": new})
        for source, state in zip(new, states, strict=True):
            if state is not None:
                raise ValueError(f"{_label(source)} is not ready. {state[1].rstrip('.')}.")

    def visible(token, monitor_id):
        """The monitor, caller id and whether the caller acts as admin; 404 when hidden."""
        try:
            monitor = service.monitors.get(str(monitor_id))
        except LookupError:
            raise HTTPException(404) from None
        try:
            user = identity.require(token, monitor["workspace"])["id"]
        except Denied:  # an outsider cannot tell a real id from an unknown one
            raise HTTPException(404) from None
        admin = monitor["owner"] != user
        if admin and not is_admin(monitor["workspace"], user):
            raise HTTPException(404)
        return monitor, user, admin

    @app.post("/api/buds/monitors")
    def create(request: Request, body: MonitorBody):
        token = signed_in(request, change=True)
        workspace, dot = str(body.workspace), str(body.dot)
        user = identity.require(token, workspace)["id"]
        store.rate_limit("bud-monitors:" + user, limit=CHANGE_LIMIT, seconds=3600)
        existing = service.monitors.listing(workspace, user, dot=dot, limit=1)
        if existing:
            return JSONResponse({"error": ALREADY, "id": existing[0]["id"]}, status_code=409)
        try:
            sources = _sources([source.model_dump() for source in body.sources])
            _refuse_credentials(body.goals, sources)
            schedule.parse_time(body.local_time)
            schedule.zone(body.tz)
            schedule.check_days(body.days)
            service.authority.check(workspace, user, dot)
            draft = {"workspace": workspace, "dot": dot, "owner": user}
            check_sources(draft, sources)
            context = identity.billing_context(token, workspace)
            monitor = service.monitors.create(
                workspace,
                dot,
                user,
                body.goals,
                sources,
                body.local_time,
                body.tz,
                body.days,
                billing_workspace=context["billing_workspace"],
            )
        except MonitorExists as exists:  # a create that raced past the check above
            return JSONResponse({"error": ALREADY, "id": exists.id}, status_code=409)
        except Denied:
            raise
        except ValueError as error:
            return _invalid(error)
        return {"monitor": view(monitor, Availability(), user)}

    @app.get("/api/buds/monitors")
    def listing(request: Request, workspace: UUID, dot: UUID | None = None):
        token = signed_in(request)
        workspace = str(workspace)
        user = identity.require(token, workspace)["id"]
        rows = service.monitors.listing(
            workspace,
            user,
            everyone=is_admin(workspace, user),
            dot=str(dot) if dot else None,
        )
        availability = Availability()
        return {"items": [view(row, availability, user) for row in rows]}

    @app.patch("/api/buds/monitors/{monitor_id}")
    def edit(request: Request, monitor_id: UUID, body: MonitorPatch):
        monitor, user, admin = visible(signed_in(request, change=True), monitor_id)
        store.rate_limit("bud-monitors:" + user, limit=CHANGE_LIMIT, seconds=3600)
        fields = {name: getattr(body, name) for name in body.model_fields_set}
        if any(value is None for value in fields.values()):
            return _invalid("Leave out a field you are not changing.")
        enabled = fields.pop("enabled", None)
        if admin and (fields or enabled is not False):  # an admin may only stop it
            raise Denied(ADMIN_STOP_ONLY)
        try:
            if "sources" in fields:
                fields["sources"] = _sources([source.model_dump() for source in fields["sources"]])
                _refuse_credentials(fields.get("goals", monitor["goals"]), fields["sources"])
                check_sources(monitor, fields["sources"], monitor["sources"])
            # One transaction: a failure in either part saves nothing.
            monitor = service.monitors.update(
                monitor["id"], user, is_admin=admin, enabled=enabled, **fields
            )
        except LookupError:
            raise HTTPException(404) from None
        except Denied:
            raise
        except ValueError as error:
            return _invalid(error)
        return {"monitor": view(monitor, Availability(), user)}

    @app.delete("/api/buds/monitors/{monitor_id}")
    def delete(request: Request, monitor_id: UUID):
        monitor, user, admin = visible(signed_in(request, change=True), monitor_id)
        store.rate_limit("bud-monitors:" + user, limit=CHANGE_LIMIT, seconds=3600)
        try:
            service.monitors.delete(monitor["id"], user, is_admin=admin)
        except LookupError:
            raise HTTPException(404) from None
        # Disabling only stops future runs; deleting also ends any run still in progress.
        service.tasks.cancel_monitor_tasks(monitor["id"])
        return {"deleted": True}

    @app.post("/api/buds/monitors/{monitor_id}/run")
    def run_now(request: Request, monitor_id: UUID):
        monitor, user, _ = visible(signed_in(request, change=True), monitor_id)
        # A turned-off daily update can still be run on request (the worker lets manual runs
        # through); a paused one has a problem to fix first, and the worker would cancel it.
        if monitor["paused_reason"]:
            return JSONResponse({"error": PAUSED}, status_code=409)
        for key, limit in (
            ("bud-monitor-run:" + user, RUN_LIMIT),
            ("bud-monitor-run-monitor:" + monitor["id"], RUN_LIMIT),
            ("bud-monitor-run-workspace:" + monitor["workspace"], WORKSPACE_RUN_LIMIT),
        ):
            store.rate_limit(key, limit=limit, seconds=3600)
        try:
            bud = service.authority.check(monitor["workspace"], monitor["owner"], monitor["dot"])
        except Denied as error:
            if str(error) == NOT_MEMBER and monitor["owner"] != user:
                raise Denied(CREATOR_GONE) from None
            raise
        if credential_rules(request_text(monitor).encode()):
            raise Denied(HAS_CREDENTIAL)
        # Its own run key: the day's scheduled run is neither claimed nor moved.
        task = create_task(
            service.tasks, monitor, bud, f"{monitor['id']}:manual:{int(time.time())}"
        )
        return {
            "monitor": view(monitor, Availability(), user),
            "task": _task_view(task, _Team(service.authority, monitor["workspace"])),
        }
