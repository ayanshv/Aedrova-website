"""What the Google Docs, Slides and Sheets tools share: requests, file checks, markers, cards.

Every Google tool is bound to the workspace's "google" connection row: ``Bound`` gives the
call a ``Ctx`` with the workspace's file list, the connected account (the row's resource) and
the member who connected it. A file not on the list, added under another account, or gone
from Google is refused before Google is asked.

Idempotency lives in Drive ``appProperties``, which only Aedrova's own requests can set: a
created file carries ``aedrova_create=<key>`` from the request that made it, and every write
ends by setting ``aedrova_edit=<key>``. A retry that finds its key does nothing more.
Because no Google file can carry the marker in the same request as the change, a write is
two-phase: ``begin`` first sets ``aedrova_edit=pending(key, version)`` for the file's version
the write is made against (the write itself requires that version). A retry that finds this
key's pending marker on a file whose version moved on knows the write landed and only marks
it done; one whose version is unchanged writes again.
"""

import difflib
import functools
import hashlib
import re
from contextlib import contextmanager
from dataclasses import dataclass
from urllib.parse import urlencode

from aedrova_site.bud_tools.http import Uncertain, checked_key, send
from aedrova_site.bud_tools.registry import Stale, Tool, register
from aedrova_site.google_files import NOT_LISTED, UNAVAILABLE
from aedrova_site.store import Denied

DRIVE = "https://www.googleapis.com/drive/v3/files"
SCOPES = frozenset({"https://www.googleapis.com/auth/drive.file"})
CAP_TEXT = 20000
CAP_CELLS = 500
EDIT_KEY = "aedrova_edit"
CREATE_KEY = "aedrova_create"
NEEDS_AUTHORIZATION = "Needs authorization"
NO_FOLDER = "Pick a folder for Bud files first."
TOO_LONG = "That change is too long to approve at once. Split it into smaller edits."
CONTEXT = 3  # unchanged lines kept on each side of a change in a card's excerpt
FILE_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
APPS = {"docs": "a Google Doc", "slides": "a Google Slides deck", "sheets": "a Google Sheet"}
KINDS = frozenset({"new", "edited", "proposed"})
MARKS = frozenset({"same", "added", "removed"})
PARTS = frozenset({"heading", "excerpt", "slides", "changed", "slide", "cells"})


class Gone(Denied):
    """Google answered 404: the file was deleted or Aedrova lost access to it."""

    def __init__(self):
        super().__init__(UNAVAILABLE)


def call(client, token, method, url, body=None):
    """One Google request; the decoded JSON body, or Denied. 401 means reconnect; 404 is
    ``Gone``, which ``Ctx.watching`` turns into marking the file unavailable."""
    result = send(
        client,
        "Google",
        method,
        url,
        headers={"Authorization": "Bearer " + token},
        body=body,
        refused={
            401: lambda _: Denied(NEEDS_AUTHORIZATION),
            404: lambda _: Gone(),
            410: lambda _: Gone(),
        },
    )
    if not isinstance(result, dict):
        raise Denied("Unsupported Google response.")
    return result


def path(file_id):
    """A file id safe to put in a URL path."""
    if not isinstance(file_id, str) or not FILE_ID.fullmatch(file_id):
        raise Denied(NOT_LISTED)
    return file_id


def _drive(file_id, **query):
    return DRIVE + "/" + path(file_id) + ("?" + urlencode(query) if query else "")


def marked(client, token, file_id, key):
    """True when the file's last Aedrova write carried this key."""
    found = call(client, token, "GET", _drive(file_id, fields="appProperties"))
    return (found.get("appProperties") or {}).get(EDIT_KEY) == checked_key(key)


def mark(client, token, file_id, key):
    call(
        client,
        token,
        "PATCH",
        _drive(file_id, fields="id"),
        {"appProperties": {EDIT_KEY: checked_key(key)}},
    )


def _short(text):
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def pending(key, version):
    """The marker set just before a write: this key, and the file's version it was made on.
    Hashed so key and value stay inside Drive's 124-byte property limit."""
    return "pending:" + _short(checked_key(key)) + ":" + _short(str(version))


def edit_state(client, token, file_id, key):
    """ "done" when this key's write finished, the pending marker when this key began a write
    but never confirmed it, else None."""
    found = call(client, token, "GET", _drive(file_id, fields="appProperties"))
    value = (found.get("appProperties") or {}).get(EDIT_KEY)
    if value == checked_key(key):
        return "done"
    if isinstance(value, str) and value.startswith("pending:" + _short(key) + ":"):
        return value
    return None


def begin(client, token, file_id, key, version):
    """Record that this key is about to write to the file as it is at ``version``."""
    call(
        client,
        token,
        "PATCH",
        _drive(file_id, fields="id"),
        {"appProperties": {EDIT_KEY: pending(key, version)}},
    )


def clear(client, token, file_id):
    """Remove the edit marker (Drive deletes a property set to null)."""
    call(client, token, "PATCH", _drive(file_id, fields="id"), {"appProperties": {EDIT_KEY: None}})


def created(client, token, key):
    """The file a create with this key already made, as Drive lists it, or None."""
    query = (
        "appProperties has { key='" + CREATE_KEY + "' and value='" + checked_key(key) + "' }"
        " and trashed = false"
    )
    found = call(
        client,
        token,
        "GET",
        DRIVE + "?" + urlencode({"q": query, "fields": "files(id,name,appProperties)"}),
    ).get("files")
    for item in found if isinstance(found, list) else ():
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            path(item["id"])
            return item
    return None


def create(client, token, name, mime, folder, key):
    """Make an empty Google file in the Bud folder, tagged with the create key; its id."""
    made = call(
        client,
        token,
        "POST",
        DRIVE + "?" + urlencode({"fields": "id,name"}),
        {
            "name": name,
            "mimeType": mime,
            "parents": [folder],
            "appProperties": {CREATE_KEY: checked_key(key)},
        },
    )
    return path(made.get("id"))


def card(app, file_id, title, url, meta, kind, **parts):
    """The file card a step or approval carries: file metadata plus the change alone."""
    if app not in APPS or kind not in KINDS or not set(parts) <= PARTS:
        raise ValueError("Unsupported Google file card")
    return {
        "app": app,
        "file_id": file_id,
        "title": title,
        "url": url,
        "meta": meta,
        "kind": kind,
        **{k: v for k, v in parts.items() if v is not None},
    }


def diff(old, new):
    """The line diff of a change as (op, a, b, c, d) opcodes: the one the approval card shows
    and the one a write follows, so a write rewrites only the lines the card marks."""
    return difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes()


def marks(old, new):
    """The lines of a change marked same, added or removed, in document order."""
    result = []
    for op, a, b, c, d in diff(old, new):
        if op == "equal":
            result += [{"text": line, "mark": "same"} for line in old[a:b]]
            continue
        result += [{"text": line, "mark": "removed"} for line in old[a:b]]
        result += [{"text": line, "mark": "added"} for line in new[c:d]]
    changed = [i for i, item in enumerate(result) if item["mark"] != "same"]
    return [
        item
        for i, item in enumerate(result)
        if item["mark"] != "same" or any(abs(i - c) <= CONTEXT for c in changed)
    ]


def changed_text(excerpt):
    return sum(len(item["text"]) for item in excerpt if item["mark"] != "same")


def approvable(excerpt):
    """Refuse a change too long for one approval card."""
    if changed_text(excerpt) > CAP_TEXT:
        raise Denied(TOO_LONG)
    return excerpt


def bounded(excerpt):
    """An excerpt cut to at most CAP_TEXT characters, for a result card."""
    result, used = [], 0
    for item in excerpt:
        used += len(item["text"])
        if used > CAP_TEXT:
            break
        result.append(item)
    return result


def guard(text):
    return hashlib.sha256(text.encode()).hexdigest()


def u16(text):
    """Length in UTF-16 code units, the unit of Docs and Slides indices."""
    return len(text.encode("utf-16-le")) // 2


@dataclass(frozen=True)
class Ctx:
    files: object  # GoogleFiles
    workspace: str
    account: str
    user: str

    def file(self, file_id, app):
        """The listed file's row, or Denied with why a Bud may not use it."""
        row = self.files.usable(self.workspace, path(file_id), self.account)
        if row["app"] != app:
            raise Denied("That file is not " + APPS[app] + ".")
        return row

    def folder(self):
        """The Bud folder's id; Denied while none is picked for the connected account."""
        found = self.files.folder(self.workspace)
        if not found or found.get("account") != self.account:
            raise Denied(NO_FOLDER)
        return path(found["folder_id"])

    @contextmanager
    def watching(self, file_id):
        """Mark the file unavailable when Google says it is gone."""
        try:
            yield
        except Gone:
            self.files.mark_unavailable(self.workspace, file_id)
            raise


class Bound:
    """A Google tool call that needs the workspace's file list; a Toolset binds it to the
    connection row. Unbound it refuses to run."""

    def __init__(self, call):
        self.call = call

    def __call__(self, *args, **kwargs):
        raise Denied("This Google tool is not connected to a Bud yet.")

    def bind(self, connections, row, context):
        # Read lazily: listing a toolset never fails here; a call without the file list does.
        ctx = Ctx(
            files=getattr(connections, "google_files", None),
            workspace=row.get("workspace", ""),
            account=row["resource"],
            user=row.get("connected_by") or "",
        )
        return functools.partial(self.call, ctx)


def risk(app):
    """A ``risk_for``: edits to created files are low, to picked files consequential."""

    def judged(ctx, workspace, input):
        row = ctx.files.usable(workspace, path(input.get("file_id")), ctx.account)
        if row["app"] != app:
            raise Denied("That file is not " + APPS[app] + ".")
        return "low" if row["origin"] == "created" else "consequential"

    return Bound(judged)


# ---------------------------------------------------------------- what every Google tool shares


def listing(app):
    """A ``list_files`` run: the workspace's files of one app with their state, and the Bud
    folder. The list is Aedrova's own; Google is not asked."""

    def list_files(ctx, client, token, resource, input, key):
        result = []
        for row in ctx.files.list(ctx.workspace, app):
            try:
                ctx.files.usable(ctx.workspace, row["file_id"], ctx.account)
                status = "ready"
            except Denied as error:
                status = str(error)
            result.append(
                {"file_id": row["file_id"], "title": row["title"], "origin": row["origin"],
                 "status": status}
            )  # fmt: skip
        folder = ctx.files.folder(ctx.workspace)
        usable = folder and folder.get("account") == ctx.account
        return {"files": result, "folder": folder["name"] if usable else None}

    return list_files


def verify(ctx, client, token, resource, result):
    with ctx.watching(result["file_id"]):
        return marked(client, token, result["file_id"], result["key"])


def made(ctx, client, token, key, title, mime, app):
    """(file id, done) for a create: the file this key already made, else a new one in the Bud
    folder, listed as ``created``. ``done`` is True when an earlier run finished filling it."""
    folder = ctx.folder()
    try:
        found = created(client, token, key)
        file_id = create(client, token, title, mime, folder, key) if found is None else found["id"]
    except Gone:
        raise Denied(NO_FOLDER) from None
    ctx.files.add(ctx.workspace, file_id, app, title, "created", ctx.account, ctx.user)
    done = found is not None and (found.get("appProperties") or {}).get(EDIT_KEY) == key
    return file_id, done


def batch(ctx, client, token, url, file_id, revision, requests):
    """One batchUpdate made against ``revision`` only (Docs and Slides share the shape)."""
    if requests:
        body = {"requests": requests, "writeControl": {"requiredRevisionId": revision}}
        with ctx.watching(file_id):
            call(client, token, "POST", url, body)


UNPROVED = "Aedrova could not tell whether this change was made. Check the file in Google."


def settled(ctx, client, token, file_id, key, fetch, landed, *, resume=False):
    """The file's content (from ``fetch``) when this key's write still has to be made, or None
    when it is done.

    This key's pending marker on a file whose revision moved on means the write may have
    landed before the worker stopped, or someone else edited. It counts as landed (marked
    done, never written again) only when ``landed(content)`` sees the change; otherwise it
    was not made.

    ``resume`` is for settling a step a stopped run left open, where "not made" must be
    proved, not assumed: only this key's pending marker on an unchanged revision proves the
    write never happened. No marker (another write may have replaced it), or a moved
    revision without the change, raises ``Uncertain``."""
    with ctx.watching(file_id):
        state = edit_state(client, token, file_id, key)
    if state == "done":
        return None
    if resume and state is None:
        raise Uncertain(UNPROVED)
    content = fetch()
    moved = state is not None and state != pending(key, content["revisionId"])
    if moved and landed(content):
        with ctx.watching(file_id):
            mark(client, token, file_id, key)
        return None
    if resume and moved:
        raise Uncertain(UNPROVED)
    return content


def commit(ctx, client, token, file_id, key, revision, write):
    """Begin, write, mark done. When Google clearly refused the write, or ``write`` found the
    file changed and stopped (``Stale``), drop the pending marker so nothing reads the refusal
    as a change that landed; an unclear outcome keeps it for the retry."""
    with ctx.watching(file_id):
        begin(client, token, file_id, key, revision)
    try:
        write()
    except Uncertain:
        raise
    except (Denied, Stale):
        try:
            with ctx.watching(file_id):
                clear(client, token, file_id)
        except Denied:
            pass  # the retry still needs proof in the file before counting anything done
        raise
    with ctx.watching(file_id):
        mark(client, token, file_id, key)


def tool(provider, name, title, description, properties, run, *, effect="write", risk="low",
         required=None, verify=None, find=None, risk_for=None, propose=None):  # fmt: skip
    """Register one Google tool; every call is bound to the workspace's file list."""
    return register(
        Tool(
            name=provider + "." + name,
            provider=provider,
            title=title,
            description=description,
            schema={
                "type": "object",
                "properties": properties,
                "required": list(properties) if required is None else required,
            },
            effect=effect,
            risk=risk,
            scopes=SCOPES,
            run=Bound(run),
            verify=Bound(verify) if verify else None,
            find=Bound(find) if find else None,
            risk_for=risk_for,
            propose=Bound(propose) if propose else None,
        )
    )
