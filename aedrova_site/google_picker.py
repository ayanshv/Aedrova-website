"""Google Picker page and the file and folder routes behind it.

Only the member who connected Google, or a workspace admin, may open the picker, add files or
set the Bud folder. Other members may read the status and the file list. The browser gets an
access token only; the refresh token never leaves the server. All routes are 404 while
``google_docs_enabled`` is off."""

from pathlib import Path
from urllib.parse import quote
from uuid import UUID

import httpx
from fastapi import HTTPException, Request
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field

from aedrova_site.store import Denied

TEMPLATES = Jinja2Templates(directory=Path(__file__).parent / "templates")
DRIVE = "https://www.googleapis.com/drive/v3/files"
FOLDER = "application/vnd.google-apps.folder"
APPS = {
    "application/vnd.google-apps.document": "docs",
    "application/vnd.google-apps.presentation": "slides",
    "application/vnd.google-apps.spreadsheet": "sheets",
}
FOLDER_NAME = "Aedrova"
# The Picker holds the token while a person browses Drive, so it must outlast that.
MIN_TOKEN_SECONDS = 600
PICKER_CSP = (
    "default-src 'self'; script-src 'self' https://apis.google.com; style-src 'self'; "
    "img-src 'self' data:; font-src 'self'; media-src 'self'; connect-src 'self'; "
    "frame-src https://docs.google.com; frame-ancestors 'none'; base-uri 'self'; "
    "form-action 'self'"
)


class WorkspaceBody(BaseModel):
    model_config = {"extra": "forbid"}
    workspace: UUID


class FilesBody(WorkspaceBody):
    ids: list[str] = Field(min_length=1, max_length=50)


class FolderBody(WorkspaceBody):
    folder_id: str = Field(min_length=1, max_length=200)


def install(app, connections, auth):
    config = connections.dots.config
    files = connections.google_files

    def enabled():
        if not config.google_docs_enabled:
            raise HTTPException(404)

    def connection(workspace):
        return next(
            (r for r in connections.workspace.rows(workspace) if r["provider"] == "google"), None
        )

    def picker_access(session, workspace):
        """(workspace, member, connection row) for someone who may pick; else Denied."""
        workspace, user = connections.member(session, str(workspace))
        row = connection(workspace)
        if not row:
            raise Denied("Connect Google first.")
        if user != row["connected_by"] and not connections.is_admin(session, workspace):
            raise Denied(f"Ask {row['resource']} to add files from Google.")
        return workspace, user, row

    def drive(token, method, url, **kwargs):
        try:
            with httpx.Client(
                transport=connections.transport, timeout=15, follow_redirects=False, trust_env=False
            ) as client:
                return client.request(
                    method, url, headers={"Authorization": "Bearer " + token}, **kwargs
                )
        except httpx.HTTPError as error:
            raise Denied("Google could not be reached. Try again shortly.") from error

    def lookup(token, file_id):
        response = drive(
            token,
            "GET",
            DRIVE + "/" + quote(file_id, safe=""),
            params={"fields": "id,name,mimeType"},
        )
        if response.status_code != 200:
            raise Denied("Google could not find that file. Pick it again.")
        data = response.json()
        return str(data.get("id", file_id)), str(data.get("name", ""))[:200], data.get("mimeType")

    @app.get("/buds/google/picker")
    def picker(request: Request, workspace: UUID, mode: str = "files"):
        session = auth(request)
        enabled()
        mode = "folder" if mode == "folder" else "files"
        try:
            _, _, row = picker_access(session, workspace)
        except Denied as error:
            return TEMPLATES.TemplateResponse(
                request=request,
                name="bud-account-error.html",
                context={"message": str(error)},
                status_code=403,
                headers={"X-Aedrova-Branded-Error": "1"},
            )
        return TEMPLATES.TemplateResponse(
            request=request,
            name="google-picker.html",
            context={"workspace": str(workspace), "mode": mode, "owner": row["resource"]},
            headers={"Content-Security-Policy": PICKER_CSP},
        )

    @app.post("/api/buds/google/picker/token")
    def token(request: Request, body: WorkspaceBody):
        session = auth(request, change=True)
        enabled()
        _, _, row = picker_access(session, body.workspace)
        access, left = connections.long_lived_access(row, MIN_TOKEN_SECONDS)
        return {
            "token": access,
            "expires_in": left,
            "api_key": config.google_picker_api_key,
            "app_id": config.google_picker_app_id,
            "owner_name": row["resource"],
        }

    @app.post("/api/buds/google/files")
    def add(request: Request, body: FilesBody):
        session = auth(request, change=True)
        enabled()
        workspace, user, row = picker_access(session, body.workspace)
        _, access, _ = connections.access(row)
        found = []
        for file_id in dict.fromkeys(body.ids):  # check every id before listing any
            identifier, title, mime = lookup(access, file_id)
            if mime not in APPS:
                raise Denied("Only Google Docs, Slides and Sheets can be added.")
            found.append((identifier, APPS[mime], title))
        for identifier, app_name, title in found:
            files.add(workspace, identifier, app_name, title, "picked", row["resource"], user)
        return {"added": [{"file_id": i, "app": a, "title": t} for i, a, t in found]}

    def save_folder(workspace, user, row, folder_id, name):
        files.set_folder(workspace, folder_id, name, row["resource"], user)
        return {"folder_id": folder_id, "name": name}

    @app.post("/api/buds/google/folder")
    def folder(request: Request, body: FolderBody):
        session = auth(request, change=True)
        enabled()
        workspace, user, row = picker_access(session, body.workspace)
        _, access, _ = connections.access(row)
        identifier, name, mime = lookup(access, body.folder_id)
        if mime != FOLDER:
            raise Denied("Pick a folder, not a file.")
        return save_folder(workspace, user, row, identifier, name)

    @app.post("/api/buds/google/folder/create")
    def folder_create(request: Request, body: WorkspaceBody):
        session = auth(request, change=True)
        enabled()
        workspace, user, row = picker_access(session, body.workspace)
        _, access, _ = connections.access(row)
        response = drive(access, "POST", DRIVE, json={"name": FOLDER_NAME, "mimeType": FOLDER})
        data = response.json() if response.status_code == 200 else {}
        if not data.get("id"):
            raise Denied("Google could not create the folder. Try again shortly.")
        return save_folder(workspace, user, row, str(data["id"]), FOLDER_NAME)

    @app.get("/api/buds/google/files")
    def listing(request: Request, workspace: UUID):
        session = auth(request)
        enabled()
        workspace, _ = connections.member(session, str(workspace))
        return {
            "files": [
                {
                    "file_id": r["file_id"],
                    "app": r["app"],
                    "title": r["title"],
                    "origin": r["origin"],
                    "account": r["account"],
                    "available": bool(r["available"]),
                }
                for r in files.list(workspace)
            ]
        }

    @app.delete("/api/buds/google/files/{file_id}")
    def remove(request: Request, file_id: str, workspace: UUID):
        session = auth(request, change=True)
        enabled()
        workspace, _, _ = picker_access(session, workspace)
        files.remove(workspace, file_id)
        return {"removed": file_id}

    @app.get("/api/buds/google/status")
    def status(request: Request, workspace: UUID):
        session = auth(request)
        enabled()
        workspace, user = connections.member(session, str(workspace))
        row = connection(workspace)
        if not row:
            return {
                "connected": False,
                "connector_user": None,
                "connector_email": None,
                "can_pick": False,
                "folder": None,
            }
        saved = files.folder(workspace)
        return {
            "connected": True,
            "connector_user": row["connected_by"],
            "connector_email": row["resource"],
            "can_pick": user == row["connected_by"] or connections.is_admin(session, workspace),
            "folder": {"id": saved["folder_id"], "name": saved["name"]} if saved else None,
        }
