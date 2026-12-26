"""Resource-scoped read adapters. No model-controlled host, credential or write operation."""

import json
import re
from dataclasses import dataclass
from urllib.parse import quote, urlencode, urlsplit
from uuid import UUID

import httpx

from aedrova_site.credential_patterns import credential_rules
from aedrova_site.store import Denied


class ProviderBusy(Denied):
    """A rate limit, timeout or outage: asking the same provider again now will not help."""


RETIRED = frozenset({"instagram", "tiktok"})

CATALOG = {
    "buffer": (
        "Buffer",
        "Marketing",
        "Social channels and publishing with your approval",
        "Buffer organization",
        {"organization": "Connected Buffer organization"},
    ),
    "github": (
        "GitHub",
        "Code & delivery",
        "Repository changes, issues, pull requests and deployments",
        "owner/repository",
        {
            "repository": "Repository",
            "changes": "Recent commits",
            "issues": "Open issues",
            "deployments": "Deployments",
        },
    ),
    # Over Supabase's hosted MCP server, pinned to one project; no native reads.
    "supabase": (
        "Supabase",
        "Code & delivery",
        "Tables, migrations, logs and advisors for one project",
        "project reference",
        {},
    ),
    "figma": (
        "Figma",
        "Design & knowledge",
        "File structure and design labels",
        "file key",
        {"design": "Design file"},
    ),
    "notion": (
        "Notion",
        "Design & knowledge",
        "An explicitly shared page, its nested blocks and its first sub-pages",
        "page UUID",
        {"page": "Page content", "workspace": "Shared pages"},
    ),
    "stripe": (
        "Stripe",
        "Finance",
        "Account balance; no customer personal data",
        "acct_ account ID",
        {"balance": "Available and pending balance"},
    ),
    "search": (
        "Web search",
        "Research",
        "Live web research with sources for your saved topic",
        "research topic",
        {"search": "Web search"},
    ),
    "vercel": (
        "Vercel",
        "Code & delivery",
        "Project metadata and recent deployments",
        "prj_ project ID",
        {"project": "Project", "deployments": "Deployments"},
    ),
    # MCP providers list no native reads: their tools come from the vendor's MCP server.
    "linear": (
        "Linear",
        "Product & planning",
        "Teams, projects, issues and comments",
        "Linear workspace",
        {},
    ),
    # Google's three apps share one "google" connection, which is never shown in the gallery.
    "google": (
        "Google",
        "Design & knowledge",
        "One Google sign-in for Docs, Slides and Sheets",
        "Google account",
        {},
    ),
    "google_docs": (
        "Google Docs",
        "Design & knowledge",
        "Files you pick or Buds create. Nothing else in your Drive.",
        "Google account",
        {},
    ),
    "google_slides": (
        "Google Slides",
        "Design & knowledge",
        "Files you pick or Buds create. Nothing else in your Drive.",
        "Google account",
        {},
    ),
    "google_sheets": (
        "Google Sheets",
        "Finance",
        "Files you pick or Buds create. Nothing else in your Drive.",
        "Google account",
        {},
    ),
    # Browser providers have no public API: a Bud opens them in the person's own browser.
    "adobe_cc": (
        "Adobe Creative Cloud",
        "Design & knowledge",
        "Creative Cloud files and apps, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "sketch": (
        "Sketch",
        "Design & knowledge",
        "Sketch documents and workspaces, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "loom": (
        "Loom",
        "Design & knowledge",
        "Loom videos and comments, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "linkedin": (
        "LinkedIn",
        "Marketing",
        "Company pages, posts and profiles, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "hootsuite": (
        "Hootsuite",
        "Marketing",
        "Social scheduling and analytics, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "gusto": (
        "Gusto",
        "Finance",
        "Payroll, benefits and team details, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "jirav": (
        "Jirav",
        "Finance",
        "Budgets, forecasts and reports, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "google_scholar": (
        "Google Scholar",
        "Research",
        "Academic papers and citations, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "pitchbook": (
        "PitchBook",
        "Research",
        "Company, deal and investor data, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "statista": (
        "Statista",
        "Research",
        "Market statistics and reports, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "g2": (
        "G2",
        "Research",
        "Software reviews and comparisons, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "similarweb": (
        "Similarweb",
        "Research",
        "Website traffic and competitor insights, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "exploding_topics": (
        "Exploding Topics",
        "Research",
        "Rising trends and topics, opened in your browser",
        "Opens in your browser",
        {},
    ),
    "usertesting": (
        "UserTesting",
        "Product & planning",
        "Usability tests and recordings, opened in your browser",
        "Opens in your browser",
        {},
    ),
}
# The resource an MCP connection stores: the whole vendor account the member signed in to.
MCP_RESOURCE = "workspace"
# MCP providers pinned to one resource the member picks after sign-in, by its pattern.
MCP_PINNED = {"supabase": r"[a-z]{20}"}
# The resource a browser connection stores: the tool itself, used in the person's browser.
BROWSER_RESOURCE = "browser"


@dataclass(frozen=True)
class Meta:
    """How a provider connects and which Bud roles it fits.

    ``roles`` maps a role key to whether the tool is recommended for it; a role that is not
    listed cannot use the provider's tools at all."""

    kind: str
    roles: dict[str, bool]
    home: str = ""
    domains: tuple[str, ...] = ()


META = {
    "buffer": Meta("native", {"marketing": True, "product": False}),
    "github": Meta("native", {"builder": True, "product": False}),
    "supabase": Meta("mcp", {"builder": True, "product": False}),
    "figma": Meta(
        "native", {"designer": True, "product": False, "marketing": False, "builder": False}
    ),
    "notion": Meta(
        "native",
        {
            "designer": True,
            "research": True,
            "product": True,
            "builder": False,
            "marketing": False,
            "finance": False,
        },
    ),
    "stripe": Meta("native", {"finance": True, "product": False, "marketing": False}),
    "search": Meta(
        "native",
        {
            "research": True,
            "builder": False,
            "designer": False,
            "marketing": False,
            "finance": False,
            "product": False,
        },
    ),
    "vercel": Meta("native", {"builder": True, "product": False}),
    "linear": Meta("mcp", {"product": True, "builder": True}),
    "google": Meta("native", {}),
    "google_docs": Meta(
        "native",
        {
            "product": True,
            "research": True,
            "marketing": True,
            "builder": False,
            "designer": False,
            "finance": False,
        },
    ),
    "google_slides": Meta(
        "native",
        {
            "product": True,
            "marketing": True,
            "builder": False,
            "designer": False,
            "finance": False,
            "research": False,
        },
    ),
    "google_sheets": Meta(
        "native",
        {
            "finance": True,
            "product": True,
            "marketing": True,
            "builder": False,
            "designer": False,
            "research": False,
        },
    ),
}


def _browser(home, *roles):
    """A browser provider: recommended for each listed role, known by its home host and that
    host's registrable parent (every home here is a plain two-label domain or a subdomain of
    one)."""
    host = urlsplit(home).hostname
    parent = ".".join(host.split(".")[-2:])
    domains = (host,) if host == parent else (host, parent)
    return Meta("browser", {role: True for role in roles}, home, domains)


META.update(
    {
        "adobe_cc": _browser("https://creativecloud.adobe.com", "designer"),
        "sketch": _browser("https://www.sketch.com", "designer"),
        "loom": _browser("https://www.loom.com", "designer", "product"),
        "linkedin": _browser("https://www.linkedin.com", "marketing", "research"),
        "hootsuite": _browser("https://hootsuite.com", "marketing"),
        "gusto": _browser("https://app.gusto.com", "finance"),
        "jirav": _browser("https://app.jirav.com", "finance"),
        "google_scholar": _browser("https://scholar.google.com", "research"),
        "pitchbook": _browser("https://my.pitchbook.com", "research"),
        "statista": _browser("https://www.statista.com", "research"),
        "g2": _browser("https://www.g2.com", "research", "marketing"),
        "similarweb": _browser("https://pro.similarweb.com", "research", "marketing"),
        "exploding_topics": _browser("https://explodingtopics.com", "research", "marketing"),
        "usertesting": _browser("https://app.usertesting.com", "product"),
    }
)
assert set(META) == set(CATALOG), "Every catalog provider needs a META entry"


# The apps a Bud uses; they all run over the single "google" connection row.
GOOGLE_APPS = ("google_docs", "google_slides", "google_sheets")


def connection_provider(provider):
    """The provider whose stored connection a tool uses: "google" for each Google app."""
    return "google" if provider in GOOGLE_APPS else provider


def is_google(provider):
    """True for a Google app or the shared Google connection."""
    return provider == "google" or provider in GOOGLE_APPS


def is_browser(provider):
    """True for a provider a Bud uses only in the person's own browser."""
    meta = META.get(provider)
    return meta is not None and meta.kind == "browser"


def mcp_setup(provider, config):
    """Copy for an MCP provider whose connection is still switched off, else "".

    Each MCP provider has its own ``<provider>_mcp`` flag, default off."""
    if META.get(provider) is None or META[provider].kind != "mcp":
        return ""
    if getattr(config, provider + "_mcp", False):
        return ""
    return CATALOG[provider][0] + " is being set up. It will be available soon."


def fits(provider, role):
    """True when a Bud with this role key may use the provider's tools."""
    meta = META.get(provider)
    return meta is not None and role in meta.roles


NOTION_VERSION = "2026-03-11"
NOTION_PREFIXES = {
    "heading_1": "# ",
    "heading_2": "## ",
    "heading_3": "### ",
    "bulleted_list_item": "- ",
    "numbered_list_item": "1. ",
    "quote": "> ",
    "callout": "Note: ",
    "toggle": "> ",
}


def notion_text(items):
    return "".join(str(t.get("plain_text", "")) for t in items if isinstance(t, dict))


def notion_title(page):
    properties = page.get("properties", {})
    return (
        next(
            (
                notion_text(v.get("title", []))
                for v in properties.values()
                if isinstance(v, dict) and v.get("type") == "title"
            ),
            "",
        )[:300]
        or "Untitled page"
    )


def notion_line(block):
    """One readable line for a block. Unknown block types contribute nothing."""
    kind = block.get("type")
    data = block.get(kind, {}) if isinstance(kind, str) else {}
    if not isinstance(data, dict):
        return ""
    if kind == "child_page":
        return "[Page] " + str(data.get("title", ""))[:200]
    if kind == "child_database":
        return "[Database, not read] " + str(data.get("title", ""))[:200]
    if kind == "divider":
        return "---"
    if kind == "table_row":
        return " | ".join(
            notion_text(cell) for cell in data.get("cells", []) if isinstance(cell, list)
        )
    if kind in {"bookmark", "link_preview", "embed"}:
        return str(data.get("url", ""))[:300]
    if kind == "equation":
        return str(data.get("expression", ""))[:300]
    text = notion_text(data.get("rich_text", []))
    if not text:
        return ""
    if kind == "to_do":
        return ("[x] " if data.get("checked") else "[ ] ") + text
    if kind == "code":
        return "```" + str(data.get("language", "")) + "\n" + text + "\n```"
    return NOTION_PREFIXES.get(kind, "") + text


def notion_results(data):
    """The list in a Notion response; a missing or malformed one is never an empty page."""
    results = data.get("results")
    if not isinstance(results, list) or any(not isinstance(row, dict) for row in results):
        raise Denied("Notion returned an incomplete response. Retry shortly.")
    return results


def notion_state(requests, blocks):
    """Budgets for one page. ``gaps`` collects, in order, what the read left out."""
    return {
        "requests": requests,
        "blocks": blocks,
        "limits": {"requests": requests, "blocks": blocks},
        "seen": set(),
        "gaps": {},
    }


def notion_spent(state):
    """True, with the gap noted, when a budget is used up and there is still more to read."""
    for budget in ("requests", "blocks"):
        if state[budget] <= 0:
            state["gaps"][f"content past {state['limits'][budget]} {budget} was not read"] = True
            return True
    return False


def notion_blocks(get, headers, block_id, state, depth=0):
    """Read a page's blocks with pagination and nesting, inside fixed request/block budgets."""
    lines, pages, cursor, cursors = [], [], None, set()
    while not notion_spent(state):
        state["requests"] -= 1
        url = "https://api.notion.com/v1/blocks/" + block_id + "/children?page_size=100"
        if cursor:
            url += "&start_cursor=" + quote(cursor, safe="")
        data = get(url, headers=headers)
        for block in notion_results(data):
            try:
                identifier = str(UUID(str(block.get("id", ""))))
            except ValueError:
                identifier = None
            if identifier in state["seen"]:
                continue  # Notion repeated itself; the text is already here
            if state["blocks"] <= 0:
                break  # the loop condition notes the gap
            state["blocks"] -= 1
            line = notion_line(block)
            if line:
                lines.append("  " * depth + line)
            if identifier is None:
                if block.get("has_children") or block.get("type") == "child_page":
                    state["gaps"]["Notion sent an incomplete response"] = True
                continue
            state["seen"].add(identifier)
            if block.get("type") == "child_page":
                title = str(block.get("child_page", {}).get("title", ""))[:200] or "Untitled page"
                pages.append((identifier, title))
            elif block.get("has_children") and block.get("type") not in {
                "child_database",
                "unsupported",
            }:
                if depth >= 3:
                    state["gaps"]["content nested past three levels was not read"] = True
                    continue
                inner, nested = notion_blocks(get, headers, identifier, state, depth + 1)
                lines.extend(inner)
                pages.extend(nested)
        else:
            if not data.get("has_more"):
                break
            cursor = data.get("next_cursor")
            if not isinstance(cursor, str) or not cursor:
                state["gaps"]["Notion sent an incomplete response"] = True
                break
            if cursor in cursors:
                state["gaps"]["Notion repeated the same position, so reading stopped"] = True
                break
            cursors.add(cursor)
    return lines, pages


def notion_sub_pages(get, headers, sub_pages, state):
    """The first five sub-pages, and notes on what was left out. One failing never loses the rest,
    except an expired sign-in, which fails every read."""
    children, notes, tried = [], [], 0
    for identifier, title in sub_pages[:5]:
        if state["requests"] < 3:
            break
        state["requests"] -= 3
        tried += 1
        name, own = f'Sub-page "{title}": ', notion_state(3, 80)
        try:
            inner, deeper = notion_blocks(get, headers, identifier, own)
        except ProviderBusy as error:
            notes.append(name + "could not be read. " + str(error))
            break
        except Denied as error:
            if str(error) == "Needs authorization":
                raise
            notes.append(name + "could not be read. " + str(error))
            continue
        except (AttributeError, TypeError):
            notes.append(name + "could not be read. Unsupported provider response.")
            continue
        text = "\n".join(inner)
        children.append({"title": title, "text": text[:5000]})
        notes.extend(name + gap for gap in own["gaps"])
        if len(text) > 5000:
            notes.append(name + "text past 5,000 characters was cut")
        if deeper:
            count = f"{len(deeper)} page{'s' if len(deeper) > 1 else ''}"
            notes.append(name + count + " inside it not read")
    unread = len(sub_pages) - tried
    if unread:
        notes.append(f"{unread} sub-page{'s were' if unread > 1 else ' was'} not read")
    return children, notes


def descriptor(key):
    name, group, description, hint, tools = CATALOG[key]
    if is_browser(key):
        return {
            "id": key,
            "name": name,
            "group": group,
            "description": description,
            "resource_hint": hint,
            "tools": tools,
            "auth": "None",
            "permissions": (
                "Buds open " + name + " in your own browser on your computer. "
                "Aedrova stores no password or token."
            ),
            "configurable": True,
            "available": True,
        }
    return {
        "id": key,
        "name": name,
        "group": group,
        "description": description,
        "resource_hint": hint,
        "tools": tools,
        "auth": "Access token",
        "permissions": (
            "Post read/write access. Select channels and approve each post in Social."
            if key == "buffer"
            else "Read-only: " + description
        ),
        "configurable": True,
        "available": True,
    }


def validate_resource(provider, value):
    value = value.strip()
    if provider not in CATALOG or not value or len(value) > 200:
        raise Denied("Choose a supported tool and resource.")
    meta = META.get(provider)
    if meta is not None and meta.kind == "mcp":
        if provider in MCP_PINNED:
            if not re.fullmatch(MCP_PINNED[provider], value):
                raise Denied("Choose a " + CATALOG[provider][0] + " project from your account.")
            return value
        if value != MCP_RESOURCE:
            raise Denied("Connect " + CATALOG[provider][0] + " through account sign-in.")
        return value
    if meta is not None and meta.kind == "browser":
        if value != BROWSER_RESOURCE:
            raise Denied(CATALOG[provider][0] + " opens in your browser; it needs no resource.")
        return value
    if provider == "search":
        if len(value) < 3 or any(ord(c) < 32 for c in value):
            raise Denied("Enter a research topic of 3–200 characters.")
        return value
    if provider in {"notion"}:
        try:
            return str(UUID(value))
        except ValueError:
            raise Denied("Use the page or team UUID, not its URL.") from None
    provider = connection_provider(provider)
    patterns = {
        "google": r"[A-Za-z0-9._%+'-]{1,64}@[A-Za-z0-9.-]{1,120}\.[A-Za-z]{2,24}",
        "buffer": r"[A-Za-z0-9_-]{1,120}",
        "github": r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}",
        "figma": r"[A-Za-z0-9_-]{5,100}",
        "stripe": r"acct_[A-Za-z0-9]{5,100}",
        "vercel": r"prj_[A-Za-z0-9]{5,100}",
    }
    if not re.fullmatch(patterns[provider], value) or ".." in value:
        raise Denied("Use the resource identifier shown for this tool, not a URL or credentials.")
    return value


class ReadProvider:
    def __init__(self, key, *, transport=None):
        self.key = key
        self.transport = transport
        self.client = httpx.Client(
            timeout=httpx.Timeout(12, connect=5),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    def close(self):
        self.client.close()

    def request(self, token, url, *, headers=None, body=None, list_response=False):
        try:
            with self.client.stream(
                "POST" if body is not None else "GET",
                url,
                headers=headers or {"Authorization": "Bearer " + token},
                json=body,
            ) as response:
                if response.status_code == 401:
                    raise Denied("Needs authorization")
                if response.status_code in {403, 404}:
                    raise Denied("Permission issue")
                if response.status_code == 429:
                    raise ProviderBusy("Provider rate limit reached. Try again later.")
                response.raise_for_status()
                payload = bytearray()
                for block in response.iter_bytes():
                    payload.extend(block)
                    if len(payload) > 512 * 1024:
                        raise Denied("Provider data is too large. Choose a smaller resource.")
                result = json.loads(payload)
                if not isinstance(result, list if list_response else dict):
                    raise Denied("Unsupported provider response.")
                return result
        except Denied:
            raise
        except (httpx.HTTPError, ValueError):
            raise ProviderBusy("The provider is temporarily unavailable. Retry shortly.") from None

    def execute(self, token, resource, tool, *, oauth=False):
        try:
            return self._execute(token, resource, tool, oauth=oauth)
        except (AttributeError, TypeError, KeyError, IndexError):
            raise Denied("Unsupported provider response. Retry shortly.") from None

    def _execute(self, token, resource, tool, *, oauth=False):
        resource = validate_resource(self.key, resource)
        if tool not in CATALOG[self.key][4]:
            raise Denied("This tool is not available.")
        if self.key == "buffer":
            from aedrova_site.social.providers import BufferAdapter

            adapter = BufferAdapter(transport=self.transport)
            try:
                row = next((r for r in adapter.organizations(token) if r["id"] == resource), None)
                if not row:
                    raise Denied("Choose an organization from your Buffer account.")
                return {"records": row, "untrusted": True}
            finally:
                adapter.close()
        get = lambda url, **kw: self.request(token, url, **kw)  # noqa: E731
        records = None
        source = ""
        coverage = "Bounded resource snapshot; no complete-history claim"
        if self.key == "notion":
            headers = {"Authorization": "Bearer " + token, "Notion-Version": NOTION_VERSION}
            if tool == "workspace":
                found = get(
                    "https://api.notion.com/v1/search",
                    headers=headers,
                    body={
                        "page_size": 25,
                        "filter": {"property": "object", "value": "page"},
                        "sort": {"direction": "descending", "timestamp": "last_edited_time"},
                    },
                )
                records = {
                    "pages": [
                        {
                            "title": notion_title(page),
                            "id": str(page.get("id", ""))[:40],
                            "last_edited": str(page.get("last_edited_time", ""))[:30],
                        }
                        for page in notion_results(found)[:25]
                        if not (page.get("archived") or page.get("in_trash"))
                    ]
                }
                source = "https://www.notion.so/"
                coverage = "The 25 most recently edited pages shared with Aedrova; titles only"
            else:
                page = get("https://api.notion.com/v1/pages/" + resource, headers=headers)
                if page.get("id", "").replace("-", "") != resource.replace("-", ""):
                    raise Denied("Notion returned a different page.")
                state = notion_state(18, 300)
                lines, sub_pages = notion_blocks(get, headers, resource, state)
                children, notes = notion_sub_pages(get, headers, sub_pages, state)
                text = "\n".join(lines)
                left_out = ["This page: " + gap for gap in state["gaps"]] + notes
                if len(text) > 20000:
                    left_out.insert(0, "This page: text past 20,000 characters was cut")
                records = {
                    "title": [notion_title(page)],
                    # Before the text: a Bud's tool loop may cut a long result short.
                    "truncated": bool(left_out),
                    "left_out": left_out,
                    "text": text[:20000],
                    "sub_pages": children,
                }
                source = "https://www.notion.so/" + resource.replace("-", "")
                coverage = (
                    "Up to 300 blocks nested three levels deep and the first 5 sub-pages, "
                    "up to 80 blocks each; "
                    "databases, images and files are not read"
                )
        elif self.key == "figma":
            row = get(
                "https://api.figma.com/v1/files/" + resource + "?depth=2",
                headers={"Authorization": "Bearer " + token} if oauth else {"X-Figma-Token": token},
            )
            if not isinstance(row.get("name"), str) or not isinstance(row.get("document"), dict):
                raise Denied("Unsupported Figma response.")
            records = {
                "name": row.get("name"),
                "last_modified": row.get("lastModified"),
                "pages": [
                    {
                        "name": p.get("name"),
                        "frames": [
                            str(f.get("name", ""))[:300] for f in p.get("children", [])[:20]
                        ],
                    }
                    for p in row.get("document", {}).get("children", [])[:20]
                ],
            }
            source = "https://www.figma.com/design/" + resource
            coverage = "Top 20 pages and 20 top-level frames per page; no image analysis"
        elif self.key == "stripe":
            if not oauth and not token.startswith(("rk_live_", "rk_test_")):
                raise Denied(
                    "Use a restricted read-only Stripe key, not a secret or publishable key."
                )
            account = get("https://api.stripe.com/v1/account")
            if account.get("id") != resource:
                raise Denied("This key belongs to a different Stripe account.")
            row = get("https://api.stripe.com/v1/balance")
            records = {
                "livemode": row.get("livemode"),
                **{
                    k: [
                        {"amount": r.get("amount"), "currency": r.get("currency")}
                        for r in row.get(k, [])[:20]
                    ]
                    for k in ("available", "pending")
                },
            }
            source = "https://dashboard.stripe.com/balance"
            coverage = "Balance in minor currency units; not revenue, profit or accounting advice"
        elif self.key == "search":
            row = get(
                "https://api.search.brave.com/res/v1/web/search?"
                + urlencode({"q": resource, "count": 5}),
                headers={"X-Subscription-Token": token, "Accept": "application/json"},
            )
            records = [
                {k: str(r.get(k, ""))[:1500] for k in ("title", "url", "description")}
                for r in row.get("web", {}).get("results", [])[:5]
            ]
            source = "https://search.brave.com/search?" + urlencode({"q": resource})
            coverage = "Up to 5 search snippets; linked pages are not fetched"
        elif self.key == "vercel":
            team = oauth.get("team", "") if isinstance(oauth, dict) else ""
            if team and not re.fullmatch(r"team_[A-Za-z0-9]{1,100}", team):
                raise Denied("Unsupported Vercel account.")
            if tool == "project":
                row = get(
                    "https://api.vercel.com/v9/projects/"
                    + resource
                    + ("?" + urlencode({"teamId": team}) if team else "")
                )
                if row.get("id") != resource:
                    raise Denied("Vercel returned a different project.")
                records = {k: row.get(k) for k in ("id", "name", "framework", "updatedAt")}
            else:
                row = get(
                    "https://api.vercel.com/v6/deployments?"
                    + urlencode(
                        {"projectId": resource, "limit": 10, **({"teamId": team} if team else {})}
                    )
                )
                records = [
                    {k: r.get(k) for k in ("uid", "name", "state", "created", "target")}
                    for r in row.get("deployments", [])[:10]
                ]
            source = "https://vercel.com/dashboard"
        else:
            raise Denied("This provider has no adapter.")

        serialized = json.dumps(records, ensure_ascii=False)
        if len(serialized.encode()) > 64 * 1024:
            raise Denied("The selected evidence is too large.")
        if (
            token in serialized
            or credential_rules(serialized.encode())
            or re.search(
                r"(?:gh[pousr]_[A-Za-z0-9]{20,}|(?:sk|rk)_(?:live|test)_[A-Za-z0-9]+|"
                r"sk-[A-Za-z0-9_-]{20,}|(?:sbp|ntn|figd)_[A-Za-z0-9_-]{20,}|"
                r"-----BEGIN .*PRIVATE KEY)",
                serialized,
            )
        ):
            raise Denied("Sensitive provider content was withheld.")
        return {"records": records, "source": source, "coverage": coverage, "untrusted": True}
