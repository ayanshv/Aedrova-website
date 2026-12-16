"""Who may run, approve and receive a Bud task, checked against the app's Supabase data.

The worker has no user session, so it asks security-definer functions granted only to the
backend's database role: ``public.bud_task_authority`` and ``public.post_bud_task_reply``
(desktop migration ``202612050001_bud_tasks_backend.sql``), ``public.bud_team_for_backend``
(``202612060001_bud_team_backend.sql``) and ``public.post_bud_monitor_report``
(``202612070001_bud_monitor_reports.sql``). SQLite tests inject ``functions``.
"""

import json
from uuid import NAMESPACE_URL, uuid5

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from aedrova_site.store import Denied

MEMBER_ROLES = ("owner", "admin", "member")
APPROVER_ROLES = ("owner", "admin")
REPLY_LIMIT = 8000
GONE = "This Bud is no longer available."
NOT_MEMBER = "You are no longer a member of this workspace."
QUESTION_GONE = "The question for this reply is no longer available."
ALREADY_POSTED = "This reply was already posted differently."
NO_GENERAL = "This workspace has no #general conversation to post in."
REFUSALS = {
    "42501": NOT_MEMBER,
    "P0002": GONE,
    "22023": "This reply could not be posted. Remove any credentials and keep it shorter.",
    "55000": QUESTION_GONE,
    "23505": ALREADY_POSTED,
    "AB404": NO_GENERAL,  # custom class: P0003 is Postgres's too_many_rows
}
CASTS = {"body": "text", "avatar": "jsonb", "cards": "jsonb", "state": "text"}


def denial(error):
    """The user-facing Denied for a refusal raised by the SQL functions, or None."""
    sqlstate = getattr(getattr(error, "orig", None), "sqlstate", None)
    return Denied(REFUSALS[sqlstate]) if sqlstate in REFUSALS else None


def reply_id(task_id):
    """One reply per task, so a retried post never adds a second message."""
    return str(uuid5(NAMESPACE_URL, f"aedrova:bud-task-reply:{task_id}"))


def monitor_report_id(task_id):
    """One #general post per daily update task, so a resumed run reposts to the same id."""
    return str(uuid5(NAMESPACE_URL, f"aedrova:bud-monitor-report:{task_id}"))


def channel_reply_id(task_id):
    """One answer per channel task, so a resumed run posts to the same id."""
    return str(uuid5(NAMESPACE_URL, f"aedrova:bud-channel-reply:{task_id}"))


def _bound(key, value):
    if value is None:
        return None
    return json.dumps(value) if key in ("avatar", "cards") else str(value)


def _body(text):
    body = str(text or "").strip()[:REPLY_LIMIT].strip()
    if not body:
        raise ValueError("A Bud task reply needs text.")
    return body


class Authority:
    def __init__(self, store, *, functions=None):
        self.store, self.functions = store, functions

    def _call(self, name, params, *, write):
        if self.functions is not None:
            return getattr(self.functions, name)(**params)
        if self.store.engine.dialect.name != "postgresql":
            raise RuntimeError("Bud task authority needs Postgres or injected functions.")
        casts = ", ".join(f"CAST(:{key} AS {CASTS.get(key, 'uuid')})" for key in params)
        bound = {key: _bound(key, value) for key, value in params.items()}
        try:
            with self.store.tx(write=write) as db:
                return db.execute(text(f"SELECT public.{name}({casts})"), bound).scalar_one()
        except DBAPIError as error:
            refused = denial(error)
            if refused is None:
                raise
            raise refused from error

    def _authority(self, workspace, user, dot):
        return self._call(
            "bud_task_authority",
            {"workspace": workspace, "user": user, "dot": dot},
            write=False,
        )

    def team(self, workspace):
        """The workspace's non-deleted Buds as [{id, name, role}], from the backend."""
        found = self._call("bud_team_for_backend", {"workspace": workspace}, write=False)
        return [
            {"id": str(bud.get("id")), "name": bud.get("name"), "role": bud.get("role")}
            for bud in found or ()
            if isinstance(bud, dict) and bud.get("id")
        ]

    def check(self, workspace, user, dot):
        found = self._authority(workspace, user, dot)
        if found.get("role") not in MEMBER_ROLES:
            raise Denied(NOT_MEMBER)
        bud = found.get("bud")
        if not bud or str(bud.get("workspace_id")) != str(workspace):
            raise Denied(GONE)
        return bud

    def role(self, workspace, user):
        """The user's current workspace role, or None when they are not a member."""
        role = self._authority(workspace, user, None).get("role")
        return role if role in MEMBER_ROLES else None

    def can_approve(self, workspace, user, assigned_by):
        role = self.role(workspace, user)
        if str(user) == str(assigned_by):
            return role in MEMBER_ROLES
        return role in APPROVER_ROLES and self.role(workspace, assigned_by) is not None

    def channel_access(self, workspace, user, prompt):
        """Where a mention is and whether this person may read there, or None when the
        message is not in this workspace (or is not saved yet)."""
        found = self._call(
            "bud_channel_access",
            {"workspace": workspace, "user": user, "prompt": prompt},
            write=False,
        )
        return found if isinstance(found, dict) else None

    def post_channel_reply(self, task, report, cards):
        """Post a channel task's answer beside the mention that asked for it."""
        return str(
            self._call(
                "post_bud_channel_reply",
                {
                    "id": channel_reply_id(task["id"]),
                    "workspace": task["workspace"],
                    "dot": task["dot"],
                    "user": task["assigned_by"],
                    "prompt": task["reply_to"],
                    "body": _body(report),
                    "avatar": task.get("avatar") or {},
                    "cards": cards,
                },
                write=True,
            )
        )

    def set_channel_task(self, task, state):
        """Show a channel task's public state to everyone who can read its conversation."""
        self._call(
            "set_bud_channel_task",
            {
                "task": task["id"],
                "workspace": task["workspace"],
                "dot": task["dot"],
                "user": task["assigned_by"],
                "prompt": task["reply_to"],
                "state": state,
            },
            write=True,
        )

    def post_reply(self, task, report=None):
        if report is None:
            result = task.get("result")
            report = result.get("report") if isinstance(result, dict) else result
        body = _body(report)
        if not task.get("reply_to"):
            raise ValueError("This task has no question to answer, so its reply was not posted.")
        return str(
            self._call(
                "post_bud_task_reply",
                {
                    "id": reply_id(task["id"]),
                    "workspace": task["workspace"],
                    "dot": task["dot"],
                    "user": task["assigned_by"],
                    "reply_to": task["reply_to"],
                    "body": body,
                },
                write=True,
            )
        )

    def post_monitor_report(self, task, body):
        """Post a daily update (or its out-of-budget notice) into the workspace's #general.

        The post is shared, authored by the person who owns the update and named after the
        Bud. No server-side helper builds a Bud's avatar (the desktop draws it from the Bud's
        settings), so the avatar is left empty."""
        return str(
            self._call(
                "post_bud_monitor_report",
                {
                    "id": monitor_report_id(task["id"]),
                    "workspace": task["workspace"],
                    "dot": task["dot"],
                    "owner": task["assigned_by"],
                    "body": _body(body),
                    "avatar": {},
                },
                write=True,
            )
        )
