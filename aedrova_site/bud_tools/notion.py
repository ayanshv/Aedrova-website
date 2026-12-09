"""Notion page actions inside the connected page.

The host is fixed and every target must sit under the grant's page: the tool walks the
target's parents (at most eight steps) until it reaches the connected page, and refuses
anything else. Pages and appended content carry a gray marker paragraph ``aedrova:<key>``
(Notion has no hidden text); ``find`` scans the most recently edited pages for it, because
Notion search matches titles, not block text. Setting properties is repeatable, so
``update_properties`` needs no marker.
"""

import re
from datetime import date, datetime
from uuid import UUID

from aedrova_site.bud_tools.http import checked_key, no_marker, send
from aedrova_site.bud_tools.registry import Tool, register
from aedrova_site.store import Denied

API = "https://api.notion.com/v1"
VERSION = "2026-03-11"  # the version the Notion read adapter uses
WRITE = frozenset({"aedrova:write"})
BLOCK_TEXT = 2000
MAX_BLOCKS = 100  # Notion's limit per request, marker included
FIND_PAGES = 20
SCAN_REQUESTS = 40
ID = {"type": "string", "maxLength": 36, "description": "Notion page or database id"}
MARKDOWN = {
    "type": "string",
    "maxLength": 20000,
    "description": "Markdown: headings, paragraphs, '-' bullets and ``` code blocks",
}
PROPERTIES = {
    "type": "object",
    "maxProperties": 25,
    "propertyNames": {"maxLength": 100},
    "additionalProperties": {"type": "string", "maxLength": 2000},
    "description": "Property name to value. Several select values are comma separated.",
}
LANGUAGES = {
    "bash", "c", "c++", "css", "go", "html", "java", "javascript", "json", "kotlin",
    "markdown", "python", "ruby", "rust", "shell", "sql", "swift", "typescript", "yaml",
}  # fmt: skip
PARENTS = {
    "page_id": "page",
    "database_id": "database",
    "block_id": "block",
    "data_source_id": "data_source",
}
PATHS = {"page": "pages", "database": "databases", "block": "blocks", "data_source": "data_sources"}


def _call(client, token, method, path, body=None):
    result = send(
        client,
        "Notion",
        method,
        API + path,
        headers={"Authorization": "Bearer " + token, "Notion-Version": VERSION},
        body=body,
        missing="Notion could not find that page. Share it with Aedrova or check the id.",
    )
    if not isinstance(result, dict):
        raise Denied("Unsupported Notion response.")
    return result


def _id(value):
    try:
        return str(UUID(str(value)))
    except ValueError:
        raise Denied("Use a Notion page or database id, not a link.") from None


def _inside(client, token, resource, kind, object_id, obj=None):
    """Refuse a target that is not the connected page or below it."""
    root = _id(resource)
    for _ in range(8):
        if _id(object_id) == root:
            return
        if obj is None:
            obj = _call(client, token, "GET", "/" + PATHS[kind] + "/" + _id(object_id))
        parent = obj.get("parent") or {}
        kind = PARENTS.get(parent.get("type"))
        if not kind or not parent.get(parent["type"]):
            break
        object_id, obj = parent[parent["type"]], None
    raise Denied("That Notion page is outside this Bud's connected Notion page.")


# ---------------------------------------------------------------- blocks


def _rich(text, **annotations):
    item = {"type": "text", "text": {"content": text}}
    if annotations:
        item["annotations"] = annotations
    return [item]


def _block(kind, text, **extra):
    return {"object": "block", "type": kind, kind: {"rich_text": _rich(text), **extra}}


def _chunks(text):
    return [text[i : i + BLOCK_TEXT] for i in range(0, len(text), BLOCK_TEXT)] or [""]


def blocks(markdown):
    """Markdown to paragraph, heading, bulleted-list and code blocks of at most 2000 chars."""
    result, code, language = [], None, "plain text"

    def add(kind, text, **extra):
        result.extend(_block(kind, part, **extra) for part in _chunks(text))

    for line in (markdown or "").splitlines():
        stripped = line.strip()
        if code is not None:
            if stripped.startswith("```"):
                add("code", "\n".join(code), language=language)
                code = None
            else:
                code.append(line)
            continue
        if stripped.startswith("```"):
            code, name = [], stripped[3:].strip().lower()
            language = name if name in LANGUAGES else "plain text"
        elif not stripped:
            continue
        elif heading := re.fullmatch(r"(#{1,6}) (.*)", stripped):
            add("heading_" + str(min(len(heading[1]), 3)), heading[2].strip())
        elif stripped[:2] in {"- ", "* "}:
            add("bulleted_list_item", stripped[2:].strip())
        else:
            add("paragraph", stripped)
    if code is not None:
        add("code", "\n".join(code), language=language)
    if len(result) >= MAX_BLOCKS:
        raise Denied("The Notion content is too long. Split it into smaller parts.")
    return result


def _marker(key):
    return "aedrova:" + checked_key(key)


def _marker_block(key):
    return {
        "object": "block",
        "type": "paragraph",
        "paragraph": {"rich_text": _rich(_marker(key), color="gray")},
    }


def _plain(items):
    return "".join(str(t.get("plain_text", "")) for t in items or () if isinstance(t, dict))


def _title(page):
    for value in (page.get("properties") or {}).values():
        if isinstance(value, dict) and value.get("type") == "title":
            return _plain(value.get("title"))
    return ""


def _has_marker(client, token, block_id, key, budget):
    """Look through a page's top-level blocks for the marker, within a request budget."""
    marker, cursor = _marker(key), None
    while budget[0] > 0:
        budget[0] -= 1
        path = "/blocks/" + _id(block_id) + "/children?page_size=100"
        page = _call(client, token, "GET", path + ("&start_cursor=" + cursor if cursor else ""))
        for block in page.get("results", []):
            content = block.get(block.get("type"), {}) if isinstance(block, dict) else {}
            if isinstance(content, dict) and _plain(content.get("rich_text")).strip() == marker:
                return True
        cursor = page.get("next_cursor")
        if not page.get("has_more") or not isinstance(cursor, str) or len(cursor) > 200:
            return False
    return False


def verify_marked(client, token, resource, result):
    if result.get("title") is not None:
        page = _call(client, token, "GET", "/pages/" + _id(result["id"]))
        if page.get("in_trash") or page.get("archived") or _title(page) != result["title"]:
            return False
    return _has_marker(client, token, result["id"], result["key"], [SCAN_REQUESTS])


def find_marked(client, token, resource, key, input=None):
    found = _call(
        client,
        token,
        "POST",
        "/search",
        {
            "filter": {"property": "object", "value": "page"},
            "sort": {"direction": "descending", "timestamp": "last_edited_time"},
            "page_size": FIND_PAGES,
        },
    )
    budget = [SCAN_REQUESTS]
    for page in found.get("results", [])[:FIND_PAGES]:
        if not isinstance(page, dict) or page.get("object") != "page":
            continue
        try:
            page_id = _id(page.get("id"))
        except Denied:
            continue
        if _has_marker(client, token, page_id, key, budget):
            return {
                "id": page_id,
                "url": str(page.get("url", "")),
                "title": _title(page),
                "key": key,
            }
    return None


# ---------------------------------------------------------------- properties


def _number(text):
    try:
        value = float(text)
    except ValueError:
        raise Denied("Use a number for that Notion property.") from None
    return int(value) if value.is_integer() and abs(value) < 2**53 else value


def _value(name, kind, text):
    """A plain string from the model, turned into the Notion value for the property type."""
    if kind in {"title", "rich_text"}:
        return {kind: _rich(text)}
    if kind == "number":
        return {"number": _number(text)}
    if kind == "checkbox":
        if text.strip().lower() not in {"true", "false", "yes", "no"}:
            raise Denied("Use true or false for the Notion property " + name + ".")
        return {"checkbox": text.strip().lower() in {"true", "yes"}}
    if kind in {"select", "status"}:
        return {kind: {"name": text.strip()}}
    if kind == "multi_select":
        return {"multi_select": [{"name": s.strip()} for s in text.split(",") if s.strip()]}
    if kind == "date":
        try:
            (datetime if "T" in text else date).fromisoformat(text.strip())
        except ValueError:
            raise Denied("Use an ISO date for the Notion property " + name + ".") from None
        return {"date": {"start": text.strip()}}
    if kind in {"url", "email", "phone_number"}:
        return {kind: text}
    raise Denied("A Bud cannot set the Notion property " + name + " yet.")


def _read(kind, value):
    """The comparable plain form of a property value, from a request or a read-back."""
    inner = value.get(kind) if isinstance(value, dict) else None
    if kind in {"title", "rich_text"}:
        return _plain(inner)
    if kind in {"select", "status"}:
        return inner.get("name") if isinstance(inner, dict) else None
    if kind == "multi_select":
        return [item.get("name") for item in inner or () if isinstance(item, dict)]
    if kind == "date":
        return str((inner or {}).get("start") or "")[:10]
    return inner


def _properties(schema, values):
    """(request properties, expected plain values) from the target's property types."""
    request, expected = {}, {}
    for name, text in values.items():
        kind = (schema.get(name) or {}).get("type") if isinstance(schema, dict) else None
        if not kind:
            raise Denied("Notion has no property named " + name + ".")
        value = _value(name, kind, text)
        request[name] = value
        sent = value[kind]
        if kind in {"title", "rich_text"}:
            sent = [{"plain_text": text}]
        expected[name] = [kind, _read(kind, {kind: sent})]
    return request, expected


# ---------------------------------------------------------------- tools


def create_page(client, token, resource, input, key):
    no_marker(input["title"], input.get("markdown"))
    parent = _id(input["parent_id"])
    children = [*blocks(input.get("markdown")), _marker_block(key)]
    _inside(client, token, resource, "page", parent)
    row = _call(
        client,
        token,
        "POST",
        "/pages",
        {
            "parent": {"type": "page_id", "page_id": parent},
            "properties": {"title": {"title": _rich(input["title"])}},
            "children": children,
        },
    )
    return {
        "id": _id(row.get("id")),
        "url": str(row.get("url", "")),
        "title": input["title"],
        "key": key,
    }


def append(client, token, resource, input, key):
    no_marker(input.get("markdown"))
    page = _id(input["page_id"])
    children = [*blocks(input["markdown"]), _marker_block(key)]
    _inside(client, token, resource, "page", page)
    _call(client, token, "PATCH", "/blocks/" + page + "/children", {"children": children})
    return {"id": page, "title": None, "key": key}


def update_properties(client, token, resource, input, key):
    checked_key(key)
    no_marker(*input["properties"].values())
    page_id = _id(input["page_id"])
    page = _call(client, token, "GET", "/pages/" + page_id)
    _inside(client, token, resource, "page", page_id, page)
    request, expected = _properties(page.get("properties"), input["properties"])
    _call(client, token, "PATCH", "/pages/" + page_id, {"properties": request})
    return {"id": page_id, "properties": expected}


def verify_properties(client, token, resource, result):
    page = _call(client, token, "GET", "/pages/" + _id(result["id"]))
    current = page.get("properties") or {}
    return all(
        _read(kind, current.get(name)) == value
        for name, (kind, value) in result["properties"].items()
    )


def create_row(client, token, resource, input, key):
    no_marker(*input["properties"].values())
    database_id = _id(input["database_id"])
    database = _call(client, token, "GET", "/databases/" + database_id)
    _inside(client, token, resource, "database", database_id, database)
    sources = database.get("data_sources") or []
    if len(sources) != 1 or not isinstance(sources[0], dict):
        raise Denied("Choose a Notion database with a single data source.")
    source_id = _id(sources[0].get("id"))
    source = _call(client, token, "GET", "/data_sources/" + source_id)
    schema = source.get("properties") or {}
    request, expected = _properties(schema, input["properties"])
    titles = [value for kind, value in expected.values() if kind == "title"]
    row = _call(
        client,
        token,
        "POST",
        "/pages",
        {
            "parent": {"type": "data_source_id", "data_source_id": source_id},
            "properties": request,
            "children": [_marker_block(key)],
        },
    )
    return {
        "id": _id(row.get("id")),
        "url": str(row.get("url", "")),
        "title": titles[0] if titles else "",
        "key": key,
    }


def _tool(name, title, description, properties, run, verify, find):
    return register(
        Tool(
            name="notion." + name,
            provider="notion",
            title=title,
            description=description,
            schema={"type": "object", "properties": properties, "required": list(properties)},
            effect="write",
            risk="low",
            scopes=WRITE,
            run=run,
            verify=verify,
            find=find,
        )
    )


_tool(
    "create_page",
    "Create page",
    "Create a Notion page under the connected page or one of its subpages.",
    {"parent_id": ID, "title": {"type": "string", "maxLength": 2000}, "markdown": MARKDOWN},
    create_page,
    verify_marked,
    find_marked,
)
_tool(
    "append",
    "Add to page",
    "Add content to the end of the connected Notion page or one of its subpages.",
    {"page_id": ID, "markdown": MARKDOWN},
    append,
    verify_marked,
    find_marked,
)
_tool(
    "update_properties",
    "Update properties",
    "Set properties of a page or database row under the connected Notion page.",
    {"page_id": ID, "properties": PROPERTIES},
    update_properties,
    verify_properties,
    None,
)
_tool(
    "create_row",
    "Add database row",
    "Add a row to a database under the connected Notion page.",
    {"database_id": ID, "properties": PROPERTIES},
    create_row,
    verify_marked,
    find_marked,
)
