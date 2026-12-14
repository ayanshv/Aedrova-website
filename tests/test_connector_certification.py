"""Catalog-wide grant lifecycle checks, with synthetic provider responses only."""

import json
import time
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy import text
from test_bud_connections import connections as _connections
from test_bud_connections import system as _system
from test_dots import system as _dot_system

from aedrova_site.bud_providers import CATALOG, META, is_google
from aedrova_site.store import Denied

connections = _connections
system = _system
dot_system = _dot_system
RESOURCES = {
    "buffer": "org-1",
    "github": "owner/repository",
    "figma": "fileKey123",
    "notion": "11111111-1111-1111-1111-111111111111",
    "stripe": "acct_Test123",
    "vercel": "prj_Project123",
    "search": "startup competitor research",
}


# MCP providers have no native reads; their sign-in and tools are covered in test_mcp_*.
# Browser providers store no secret; they are covered in test_browser_connectors.
# Google's connection has no native reads; it is covered in test_google_*.
@pytest.mark.parametrize(
    "provider",
    sorted(k for k in CATALOG if META[k].kind not in {"mcp", "browser"} and not is_google(k)),
)
def test_every_catalog_grant_is_workspace_shared_reconnectable_and_revocable(connections, provider):
    service, dot, owner = connections
    # A Bud whose role can use the provider: the first role it lists.
    dot["role"] = next(iter(META[provider].roles)).title() + " · Certification"
    reader = service.providers[provider]
    reader.execute = MagicMock(return_value={"records": [], "untrusted": True})
    args = (
        "session",
        dot["workspace_id"],
        dot["id"],
        provider,
        RESOURCES[provider],
        "synthetic-private-access",
        24,
    )
    oauth = (
        {
            "oauth": dict(
                kind="oauth",
                access="synthetic-private-access",
                refresh="synthetic-refresh",
                token_expires=int(time.time()) + 3600,
            )
        }
        if provider == "buffer"
        else {}
    )
    saved = service.connect(*args, **oauth)
    assert reader.execute.call_count == len(CATALOG[provider][4])
    tool = next(iter(CATALOG[provider][4]))
    result = service.execute("session", dot["workspace_id"], dot["id"], saved["id"] + "." + tool)
    assert result["provider"] == provider and result["untrusted"]
    assert "synthetic-private-access" not in json.dumps(service.listing(dot, owner))
    with service.store.tx() as db:
        assert (
            "synthetic-private-access"
            not in db.execute(text("SELECT secret FROM workspace_connections")).scalar()
        )
    colleague = str(uuid4())

    def member(token, workspace, *, billing=False):
        if billing:
            raise Denied("Only an authorized workspace owner or admin can manage billing.")
        return {"id": colleague}

    # Another member shares the workspace connection but cannot disconnect it.
    service.dots.identity.require.side_effect = member
    assert len(service.listing(dot, colleague)) == 1
    assert service.execute("other", dot["workspace_id"], dot["id"], saved["id"] + "." + tool)
    with pytest.raises(Denied, match="Only the person who connected"):
        service.disconnect("other", dot["workspace_id"], dot["id"], saved["id"])
    # Someone outside the workspace gets nothing.
    service.dots.identity.require.side_effect = Denied("No membership")
    with pytest.raises(Denied):
        service.execute("outsider", dot["workspace_id"], dot["id"], saved["id"] + "." + tool)
    service.dots.identity.require.side_effect = None
    service.dots.identity.require.return_value = {"id": owner}
    # Changed Bud settings keep the workspace connection.
    dot["version"] += 1
    assert service.execute("session", dot["workspace_id"], dot["id"], saved["id"] + "." + tool)
    dot["version"] -= 1
    replacement = service.connect(*args, **oauth)
    assert replacement["id"] != saved["id"] and len(service.listing(dot, owner)) == 1
    with pytest.raises(Denied):
        service.execute("session", dot["workspace_id"], dot["id"], saved["id"] + "." + tool)
    service.disconnect("session", dot["workspace_id"], dot["id"], replacement["id"])
    with pytest.raises(Denied):
        service.execute("session", dot["workspace_id"], dot["id"], replacement["id"] + "." + tool)
    expiring = service.connect(*args, **oauth)
    with service.store.tx() as db:
        db.execute(text("UPDATE workspace_connections SET expires=0"))
    with pytest.raises(Denied):
        service.execute("session", dot["workspace_id"], dot["id"], expiring["id"] + "." + tool)
