"""Workspace-specific responsibilities and approval preferences for each Bud."""

import time

from sqlalchemy import text

from aedrova_site.credential_patterns import credential_rules

SCHEMA = """CREATE TABLE IF NOT EXISTS bud_profiles (
    workspace TEXT NOT NULL, dot TEXT NOT NULL,
    responsibilities TEXT NOT NULL CHECK (length(responsibilities) <= 600),
    style TEXT NOT NULL CHECK (style IN ('ask_consequential','ask_writes')),
    updated_by TEXT NOT NULL, updated BIGINT NOT NULL,
    PRIMARY KEY (workspace, dot))"""


class ProfileStore:
    def __init__(self, store):
        self.store = store
        if getattr(store, "_bud_profiles_ready", False):
            return
        with store.tx() as db:
            if store.engine.dialect.name == "postgresql":
                db.execute(text("SELECT pg_advisory_xact_lock(73114041)"))
            db.execute(text(SCHEMA))
        store._bud_profiles_ready = True

    def get(self, workspace, dot):
        key = {"workspace": workspace, "dot": dot}
        with self.store.tx(write=False) as db:
            row = (
                db.execute(
                    text(
                        "SELECT responsibilities, style FROM bud_profiles "
                        "WHERE workspace=:workspace AND dot=:dot"
                    ),
                    key,
                )
                .mappings()
                .first()
            )
        if row is None:
            return dict(key, responsibilities="", style="ask_consequential")
        return {**key, **row}

    def put(self, workspace, dot, user, responsibilities, style):
        if style not in ("ask_consequential", "ask_writes"):
            raise ValueError("Choose a working style.")
        if (
            not isinstance(responsibilities, str)
            or len(responsibilities) > 600
            or "\x00" in responsibilities
        ):
            raise ValueError("Use up to 600 characters for responsibilities.")
        if credential_rules(responsibilities.encode()):
            raise ValueError("Remove credentials from responsibilities before saving.")
        profile = dict(workspace=workspace, dot=dot, responsibilities=responsibilities, style=style)
        with self.store.tx() as db:
            db.execute(
                text("""
                INSERT INTO bud_profiles
                    (workspace, dot, responsibilities, style, updated_by, updated)
                VALUES (:workspace, :dot, :responsibilities, :style, :user, :now)
                ON CONFLICT (workspace,dot) DO UPDATE SET
                    responsibilities=excluded.responsibilities, style=excluded.style,
                    updated_by=excluded.updated_by, updated=excluded.updated
            """),
                dict(profile, user=user, now=int(time.time())),
            )
        return profile
