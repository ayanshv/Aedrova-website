"""The Google files a workspace's Buds may use, and the folder new files go in.

Only file ids and titles are kept here, never document content. A file is usable only while
it is listed, available in Google, and was added under the Google account now connected."""

import time

from sqlalchemy import text

from aedrova_site.store import Denied

LOCK = 73114014
NOT_LISTED = "That file isn't shared with Aedrova. Add it from Google first."
OTHER_ACCOUNT = "Added under another Google account. Reconnect that account to use it."
UNAVAILABLE = "That file is no longer available in Google."

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS google_files (
 workspace TEXT NOT NULL, file_id TEXT NOT NULL,
 app TEXT NOT NULL CHECK (app IN ('docs','slides','sheets')),
 title TEXT NOT NULL DEFAULT '',
 origin TEXT NOT NULL CHECK (origin IN ('picked','created')),
 account TEXT NOT NULL, added_by TEXT NOT NULL, added BIGINT NOT NULL,
 available INTEGER NOT NULL DEFAULT 1, PRIMARY KEY(workspace,file_id))""",
    """CREATE TABLE IF NOT EXISTS google_folders (
 workspace TEXT PRIMARY KEY, folder_id TEXT NOT NULL, name TEXT NOT NULL DEFAULT '',
 account TEXT NOT NULL, set_by TEXT NOT NULL, updated BIGINT NOT NULL)""",
]


class GoogleFiles:
    def __init__(self, store):
        self.store = store
        with store.tx() as db:
            if store.engine.dialect.name == "postgresql":
                db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": LOCK})
            for statement in SCHEMA:
                db.execute(text(statement))

    def add(self, workspace, file_id, app, title, origin, account, added_by):
        """List a file; a ``created`` file is never downgraded to ``picked``. Adding again
        refreshes the title and account and marks the file available."""
        with self.store.tx() as db:
            db.execute(
                text(
                    "INSERT INTO google_files(workspace,file_id,app,title,origin,account,"
                    "added_by,added,available) VALUES(:w,:f,:a,:t,:o,:c,:u,:n,1) "
                    "ON CONFLICT(workspace,file_id) DO UPDATE SET title=excluded.title,"
                    "account=excluded.account,available=1,"
                    "origin=CASE WHEN google_files.origin='created' THEN 'created' "
                    "ELSE excluded.origin END"
                ),
                {"w": workspace, "f": file_id, "a": app, "t": title, "o": origin,
                 "c": account, "u": added_by, "n": int(time.time())},
            )
            return self.row(db, workspace, file_id)

    @staticmethod
    def row(db, workspace, file_id):
        found = db.execute(
            text("SELECT * FROM google_files WHERE workspace=:w AND file_id=:f"),
            {"w": workspace, "f": file_id},
        ).mappings().first()
        return dict(found) if found else None

    def get(self, workspace, file_id):
        with self.store.tx(write=False) as db:
            return self.row(db, workspace, file_id)

    def list(self, workspace, app=None):
        sql = "SELECT * FROM google_files WHERE workspace=:w"
        args = {"w": workspace}
        if app:
            sql += " AND app=:a"
            args["a"] = app
        with self.store.tx(write=False) as db:
            rows = db.execute(text(sql + " ORDER BY added,file_id"), args).mappings().all()
        return [dict(r) for r in rows]

    def mark_unavailable(self, workspace, file_id):
        with self.store.tx() as db:
            db.execute(
                text("UPDATE google_files SET available=0 WHERE workspace=:w AND file_id=:f"),
                {"w": workspace, "f": file_id},
            )

    def remove(self, workspace, file_id):
        with self.store.tx() as db:
            db.execute(
                text("DELETE FROM google_files WHERE workspace=:w AND file_id=:f"),
                {"w": workspace, "f": file_id},
            )

    def folder(self, workspace):
        with self.store.tx(write=False) as db:
            found = db.execute(
                text("SELECT * FROM google_folders WHERE workspace=:w"), {"w": workspace}
            ).mappings().first()
        return dict(found) if found else None

    def set_folder(self, workspace, folder_id, name, account, user):
        with self.store.tx() as db:
            db.execute(
                text(
                    "INSERT INTO google_folders(workspace,folder_id,name,account,set_by,updated) "
                    "VALUES(:w,:f,:n,:a,:u,:t) ON CONFLICT(workspace) DO UPDATE SET "
                    "folder_id=excluded.folder_id,name=excluded.name,account=excluded.account,"
                    "set_by=excluded.set_by,updated=excluded.updated"
                ),
                {"w": workspace, "f": folder_id, "n": name, "a": account, "u": user,
                 "t": int(time.time())},
            )

    def usable(self, workspace, file_id, account):
        """The file's row, or ``Denied`` saying why a Bud may not touch it."""
        found = self.get(workspace, file_id)
        if not found:
            raise Denied(NOT_LISTED)
        if found["account"] != account:
            raise Denied(OTHER_ACCOUNT)
        if not found["available"]:
            raise Denied(UNAVAILABLE)
        return found
