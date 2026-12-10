"""Browser connectors: tools without a public API that a Bud opens in the person's own browser.

They store no secret, never call the vendor, never become functions, and only add a line to the
browser built-in's description for Buds whose role fits them."""

import time
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import test_bud_loop
from sqlalchemy import text
from test_bud_connections import connections, system  # noqa: F401
from test_bud_loop import WORKER, ScriptedModel, assess, finish
from test_bud_loop_browser import deps, devices
from test_dots import system as dot_system  # noqa: F401

from aedrova_site.bud_connections import ConnectionBody, WorkspaceConnectionBody
from aedrova_site.bud_providers import CATALOG, META, validate_resource
from aedrova_site.bud_tasks import loop
from aedrova_site.bud_tasks.loop import run_task
from aedrova_site.bud_tools import registry
from aedrova_site.store import Denied

env = test_bud_loop.env  # the loop tests' fixture

ENTRIES = {
    "adobe_cc": ("https://creativecloud.adobe.com", {"designer"}),
    "sketch": ("https://www.sketch.com", {"designer"}),
    "loom": ("https://www.loom.com", {"designer", "product"}),
    "linkedin": ("https://www.linkedin.com", {"marketing", "research"}),
    "hootsuite": ("https://hootsuite.com", {"marketing"}),
    "gusto": ("https://app.gusto.com", {"finance"}),
    "jirav": ("https://app.jirav.com", {"finance"}),
    "google_scholar": ("https://scholar.google.com", {"research"}),
    "pitchbook": ("https://my.pitchbook.com", {"research"}),
    "statista": ("https://www.statista.com", {"research"}),
    "g2": ("https://www.g2.com", {"research", "marketing"}),
    "similarweb": ("https://pro.similarweb.com", {"research", "marketing"}),
    "exploding_topics": ("https://explodingtopics.com", {"research", "marketing"}),
    "usertesting": ("https://app.usertesting.com", {"product"}),
}
TOOLS = Path(__file__).parent.parent / "aedrova_site" / "static" / "tools"
LINKEDIN = "Tools this team uses in the browser: LinkedIn (https://www.linkedin.com)."


# ------------------------------------------------------------------ catalog


def test_browser_entries_are_in_the_catalog_with_home_roles_and_domains():
    for key, (home, roles) in ENTRIES.items():
        meta = META[key]
        assert meta.kind == "browser", key
        assert meta.home == home
        assert meta.roles == {role: True for role in roles}
        assert CATALOG[key][4] == {}  # no native reads
        assert len(CATALOG[key]) == 5
    assert META["gusto"].domains == ("app.gusto.com", "gusto.com")
    assert META["google_scholar"].domains == ("scholar.google.com", "google.com")
    assert META["hootsuite"].domains == ("hootsuite.com",)
    assert {k for k, m in META.items() if m.kind == "browser"} == set(ENTRIES)


def test_every_browser_entry_has_a_lettermark_icon():
    for key in ENTRIES:
        svg = (TOOLS / (key + ".svg")).read_text()
        assert svg.startswith("<svg") and "currentColor" in svg, key
    assert "lettermarks, not vendor logos" in (TOOLS / "LICENSE.md").read_text()


def test_browser_resource_is_the_word_browser():
    assert validate_resource("linkedin", "browser") == "browser"
    with pytest.raises(Denied):
        validate_resource("linkedin", "https://www.linkedin.com/in/someone")


# ------------------------------------------------------------------ connecting


def test_connecting_linkedin_stores_a_browser_row_with_no_secret_and_no_provider_call(
    connections,  # noqa: F811
):
    service, dot, user = connections
    # The fixture transport accepts only Figma requests: any vendor call would fail.
    saved = service.connect_workspace("session", dot["workspace_id"], "linkedin", "browser", "", 24)
    assert saved["connected"]
    with service.store.tx() as db:
        row = (
            db.execute(text("SELECT * FROM workspace_connections WHERE id=:i"), {"i": saved["id"]})
            .mappings()
            .one()
        )
    assert row["kind"] == "browser" and row["secret"] == "" and row["scopes"] == ""
    assert row["provider"] == "linkedin" and row["resource"] == "browser"
    assert "linkedin" not in service.providers
    [item] = service.workspace_listing("session", dot["workspace_id"])
    assert item["kind"] == "browser" and item["tools"] == {}
    # Shown to Buds only through the browser guidance; never readable as a tool.
    with pytest.raises(Denied):
        service.execute("session", dot["workspace_id"], dot["id"], saved["id"] + ".page")


def test_a_browser_connector_takes_no_credential_or_sign_in(connections):  # noqa: F811
    service, dot, _ = connections
    workspace = dot["workspace_id"]
    with pytest.raises(Denied):
        service.connect_workspace("session", workspace, "linkedin", "browser", "password1", 24)
    with pytest.raises(Denied):
        service.connect_workspace(
            "session", workspace, "linkedin", "browser", "", 24, oauth={"kind": "oauth"}
        )
    with pytest.raises(Denied):  # a real tool still needs its token
        service.connect_workspace("session", workspace, "figma", "fileKey123", "", 24)


def test_connection_bodies_allow_no_credential():
    body = WorkspaceConnectionBody(provider="linkedin", resource="browser")
    assert body.credential.get_secret_value() == ""
    legacy = ConnectionBody(workspace=uuid4(), dot=uuid4(), provider="linkedin", resource="browser")
    assert legacy.credential.get_secret_value() == ""


# ------------------------------------------------------------------ toolset


class Workspace:
    def __init__(self):
        self.switched = set()

    def off(self, workspace, dot):
        return set(self.switched)


class Rows:
    """Connections holding stored workspace rows only; nothing is ever read."""

    transport = None

    def __init__(self, *providers, expires=None):
        self.workspace = Workspace()
        self.dots = SimpleNamespace(config=None)
        self.items = [
            {
                "id": str(uuid4()),
                "provider": provider,
                "resource": "browser",
                "kind": "browser",
                "secret": "",
                "expires": expires or int(time.time()) + 3600,
                "status": "Connected",
                "scopes": "",
            }
            for provider in providers
        ]

    def rows(self, dot, user, *, prune=True):
        return list(self.items)

    def access(self, grant, *, force=False):
        raise AssertionError("A browser connector has no secret to decrypt.")


def bud(role):
    return {"id": str(uuid4()), "workspace_id": str(uuid4()), "role": role}


def test_toolset_lists_fitting_browser_tools_and_never_offers_them_as_functions():
    rows = Rows("linkedin", "gusto")
    marketer = registry.toolset(rows, bud("Marketing · Grow the audience"), "user")
    assert marketer.browser == [("LinkedIn", "https://www.linkedin.com")]
    finance = registry.toolset(rows, bud("Finance · Watch revenue"), "user")
    assert finance.browser == [("Gusto", "https://app.gusto.com")]
    for toolset in (marketer, finance):
        names = [f["name"] for f in toolset.functions()]
        assert not any(n.startswith(("linkedin", "gusto")) for n in names)
        assert not any(b["provider"] in ENTRIES for b in toolset.blocked)
        assert all(row["provider"] not in ENTRIES for _, row in toolset.available)


def test_toolset_leaves_out_switched_off_expired_and_unconnected_browser_tools():
    rows = Rows("linkedin")
    rows.workspace.switched.add("linkedin")
    assert registry.toolset(rows, bud("Marketing"), "user").browser == []
    expired = Rows("linkedin", expires=int(time.time()) - 5)
    assert registry.toolset(expired, bud("Marketing"), "user").browser == []
    assert registry.toolset(Rows(), bud("Marketing"), "user").browser == []


# ------------------------------------------------------------------ loop


def run_with(env, role, *providers):
    env.functions.buds[env.dot]["role"] = role
    rows = Rows(*providers)
    devices(env)
    model = ScriptedModel(assess(), finish("Done."))
    saved = env.functions.buds[env.dot]
    env.toolset = registry.toolset(rows, saved, env.user)  # what the worker builds for this Bud
    assert run_task(env.task(), deps(env, model), WORKER) == "completed"
    [tool] = [t for t in model.calls[1]["tools"] if t["name"] == "browser"]
    return tool["description"], model


def test_marketer_browser_description_lists_linkedin(env):
    description, model = run_with(env, "Marketing · Grow the audience", "linkedin")
    assert description == loop.BROWSER_FUNCTION["description"] + " " + LINKEDIN
    assert "linkedin" not in " ".join(model.calls[1]["functions"])


def test_finance_browser_description_does_not_list_linkedin(env):
    description, _ = run_with(env, "Finance · Watch revenue and refunds", "linkedin")
    assert description == loop.BROWSER_FUNCTION["description"]
    assert "LinkedIn" not in description


def test_browser_guidance_lists_at_most_twenty_tools():
    tools = [(f"Tool {n}", f"https://t{n}.example.com") for n in range(25)]
    function = loop.browser_function(tools)
    assert function["description"].count("https://") == 20
    assert "Tool 19 (https://t19.example.com)." in function["description"]
    assert "Tool 20" not in function["description"]
    assert loop.browser_function([]) == loop.BROWSER_FUNCTION
    assert loop.BROWSER_FUNCTION["description"].endswith("waits for their computer.")
