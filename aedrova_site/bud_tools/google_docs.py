"""Google Docs tools: list, read, create, replace a section, append.

Only files on the workspace's list are touched (see ``google.py``). A section is a heading
paragraph up to the next heading of the same or higher level; Bud markdown supports ``#`` to
``###`` headings, paragraphs, ``-`` bullets and ``**bold**``. Edits to picked files wait for
approval: the card shows the whole change, and its guard (a hash of the section's text) makes
the write stop with ``Stale`` when the section changed after the preview.
"""

import re
from dataclasses import dataclass

from aedrova_site.bud_tools import google
from aedrova_site.bud_tools.google import CAP_TEXT, Bound
from aedrova_site.bud_tools.registry import Stale, Tool, register
from aedrova_site.store import Denied

API = "https://docs.googleapis.com/v1/documents/"
MIME = "application/vnd.google-apps.document"
META = "Google Docs"  # Drive reports no page count
MAX_MARKDOWN = 50000
BULLETS = "BULLET_DISC_CIRCLE_SQUARE"
NO_SECTION = "That section isn't in the document. Read the outline and use a heading from it."
EMPTY = "Add some text to write."
FILE_ID = {"type": "string", "maxLength": 200, "description": "Google Docs file id"}
MARKDOWN = {
    "type": "string",
    "maxLength": MAX_MARKDOWN,
    "description": "Markdown: #, ## and ### headings, paragraphs, '-' bullets and **bold**",
}
SECTION = {
    "type": "string",
    "maxLength": 300,
    "description": "Heading text of the section, as the outline shows it",
}


def _url(file_id):
    return "https://docs.google.com/document/d/" + file_id + "/edit"


# ---------------------------------------------------------------- reading a document


@dataclass(frozen=True)
class Paragraph:
    level: int  # 1-6 for headings, 0 otherwise
    text: str
    bullet: bool
    start: int
    end: int

    def line(self):
        if self.level:
            return "#" * self.level + " " + self.text
        return ("- " if self.bullet else "") + self.text


def _text(paragraph):
    elements = paragraph.get("elements") or ()
    content = "".join(
        str((e.get("textRun") or {}).get("content", "")) for e in elements if isinstance(e, dict)
    )
    return content.removesuffix("\n").replace("\x0b", " ")


def _level(paragraph):
    style = str((paragraph.get("paragraphStyle") or {}).get("namedStyleType", ""))
    return int(style[-1]) if re.fullmatch(r"HEADING_[1-6]", style) else 0


def _table(table):
    rows = []
    for row in table.get("tableRows") or ():
        cells = []
        for cell in row.get("tableCells") or ():
            parts = [_text(e["paragraph"]) for e in cell.get("content") or () if "paragraph" in e]
            cells.append(" ".join(p for p in parts if p))
        rows.append(" | ".join(cells))
    return "\n".join(rows)


def paragraphs(doc):
    """The body's paragraphs (a table counts as one) with their Docs indices."""
    result = []
    for item in (doc.get("body") or {}).get("content") or ():
        if not isinstance(item, dict) or "startIndex" not in item:
            continue
        if "paragraph" in item:
            p = item["paragraph"]
            text, level, bullet = _text(p), _level(p), "bullet" in p
        elif "table" in item:
            text, level, bullet = _table(item["table"]), 0, False
        else:
            continue
        result.append(Paragraph(level, text, bullet, item["startIndex"], item["endIndex"]))
    if not result:
        raise Denied("Unsupported Google response.")
    return result


def _lines(items):
    return [p.line() for p in items if p.level or p.text.strip()]


def _section(items, name):
    """(index of the heading, index after the section) for a heading name."""
    wanted = " ".join(name.split()).lower()
    for i, p in enumerate(items):
        if p.level and " ".join(p.text.split()).lower() == wanted:
            j = next((k for k in range(i + 1, len(items)) if 0 < items[k].level <= p.level), None)
            return i, len(items) if j is None else j
    raise Denied(NO_SECTION)


def _get(ctx, client, token, file_id):
    with ctx.watching(file_id):
        return google.call(client, token, "GET", API + google.path(file_id))


def _capped(text):
    return {"text": text[:CAP_TEXT], **({"truncated": True} if len(text) > CAP_TEXT else {})}


# ---------------------------------------------------------------- writing markdown


@dataclass(frozen=True)
class Block:
    level: int
    bullet: bool
    text: str
    bold: tuple  # (start, end) in UTF-16 units within text

    def line(self):
        return Paragraph(self.level, self.text, self.bullet, 0, 0).line()


def _inline(text):
    plain, bold = "", []
    for i, part in enumerate(re.split(r"\*\*(.+?)\*\*", text)):
        if i % 2:
            bold.append((google.u16(plain), google.u16(plain) + google.u16(part)))
        plain += part
    return plain, tuple(bold)


def blocks(markdown):
    result = []
    for line in (markdown or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        level, bullet = 0, False
        if heading := re.fullmatch(r"(#{1,6})\s+(.*)", stripped):
            level, stripped = min(len(heading[1]), 3), heading[2].strip()
        elif stripped[:2] in {"- ", "* "}:
            bullet, stripped = True, stripped[2:].strip()
        result.append(Block(level, bullet, *_inline(stripped)))
    return result


def _insert(at, items, *, opening=False, closing=True):
    """Requests that insert blocks at ``at`` and style every inserted paragraph.

    ``opening`` starts with a newline (inserting before a paragraph's own newline);
    ``closing`` ends with one (inserting at the start of a paragraph). Without it the last
    block takes the newline of the paragraph it was inserted into."""
    if not items:
        return []
    text = ("\n" if opening else "") + "\n".join(b.text for b in items) + ("\n" if closing else "")
    requests = [{"insertText": {"location": {"index": at}, "text": text}}]
    offset, styled = at + (1 if opening else 0), []
    for block in items:
        end = offset + google.u16(block.text) + 1
        styled.append((block, offset, end))
        offset = end
    whole = {"startIndex": styled[0][1], "endIndex": styled[-1][2]}
    requests += [
        {
            "updateParagraphStyle": {
                "range": whole,
                "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                "fields": "namedStyleType",
            }
        },
        {"deleteParagraphBullets": {"range": whole}},
        {"updateTextStyle": {"range": whole, "textStyle": {"bold": False}, "fields": "bold"}},
    ]
    for block, start, end in styled:
        span = {"startIndex": start, "endIndex": end}
        if block.level:
            requests.append(
                {
                    "updateParagraphStyle": {
                        "range": span,
                        "paragraphStyle": {"namedStyleType": "HEADING_" + str(block.level)},
                        "fields": "namedStyleType",
                    }
                }
            )
        if block.bullet:
            requests.append({"createParagraphBullets": {"range": span, "bulletPreset": BULLETS}})
        for a, b in block.bold:
            requests.append(
                {
                    "updateTextStyle": {
                        "range": {"startIndex": start + a, "endIndex": start + b},
                        "textStyle": {"bold": True},
                        "fields": "bold",
                    }
                }
            )
    return requests


def _append_requests(items, new):
    last = items[-1]
    return _insert(last.end - 1, new, opening=bool(last.text or last.level), closing=False)


def _replace_requests(items, i, j, new):
    heading, end = items[i], items[-1].end
    body_end = items[j].start if j < len(items) else end - 1
    if heading.end > body_end:  # the heading is the document's last paragraph
        return _insert(heading.end - 1, new, opening=True, closing=False)
    requests = []
    if heading.end < body_end:
        requests.append(
            {"deleteContentRange": {"range": {"startIndex": heading.end, "endIndex": body_end}}}
        )
    return requests + _insert(heading.end, new, closing=j < len(items))


def _write(ctx, client, token, file_id, doc, requests):
    if requests:
        body = {"requests": requests, "writeControl": {"requiredRevisionId": doc["revisionId"]}}
        with ctx.watching(file_id):
            google.call(client, token, "POST", API + file_id + ":batchUpdate", body)


# ---------------------------------------------------------------- tools


def _result(file_id, title, key, made):
    return {"file_id": file_id, "url": _url(file_id), "title": title, "key": key, "card": made}


def _card(file_id, title, kind, **parts):
    return google.card("docs", file_id, title, _url(file_id), META, kind, **parts)


def list_files(ctx, client, token, resource, input, key):
    result = []
    for row in ctx.files.list(ctx.workspace, "docs"):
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


def read(ctx, client, token, resource, input, key):
    file_id = input["file_id"]
    ctx.file(file_id, "docs")
    doc = _get(ctx, client, token, file_id)
    items = paragraphs(doc)
    title = str(doc.get("title", ""))
    if input.get("section"):
        i, j = _section(items, input["section"])
        return {"title": title, "section": items[i].text, **_capped("\n".join(_lines(items[i:j])))}
    headings = [{"level": p.level, "text": p.text} for p in items if p.level]
    result = {"title": title, "headings": headings[:500]}
    if not headings:
        result.update(_capped("\n".join(_lines(items))))
    return result


def create(ctx, client, token, resource, input, key):
    folder = ctx.folder()
    title = input["title"].strip() or "Untitled"
    new = blocks(input["markdown"])
    try:
        found = google.created(client, token, key)
        if found is None:
            file_id = google.create(client, token, title, MIME, folder, key)
        else:
            file_id = found["id"]
    except google.Gone:
        raise Denied(google.NO_FOLDER) from None
    ctx.files.add(ctx.workspace, file_id, "docs", title, "created", ctx.account, ctx.user)
    made = _card(file_id, title, "new")
    if found is not None and (found.get("appProperties") or {}).get(google.EDIT_KEY) == key:
        return _result(file_id, title, key, made)
    doc = _get(ctx, client, token, file_id)
    _write(ctx, client, token, file_id, doc, _append_requests(paragraphs(doc), new))
    with ctx.watching(file_id):
        google.mark(client, token, file_id, key)
    return _result(file_id, title, key, made)


def _plan(ctx, client, token, input, section):
    """(doc, requests, guard, excerpt, heading) for one edit of a listed doc."""
    file_id = input["file_id"]
    ctx.file(file_id, "docs")
    doc = _get(ctx, client, token, file_id)
    items, new = paragraphs(doc), blocks(input["markdown"])
    if section:
        i, j = _section(items, input["section"])
        old = _lines(items[i + 1 : j])
        requests, heading = _replace_requests(items, i, j, new), items[i].text
    else:
        if not new:
            raise Denied(EMPTY)
        last = max((k for k, p in enumerate(items) if p.level), default=0)
        i, j, old = last, len(items), []
        requests, heading = _append_requests(items, new), None
    current = google.guard("\n".join(_lines(items[i:j])))
    excerpt = google.marks(old, [b.line() for b in new])
    return doc, requests, current, excerpt, heading


def _propose(section):
    def propose(ctx, client, token, resource, input):
        doc, _, current, excerpt, heading = _plan(ctx, client, token, input, section)
        google.approvable(excerpt)
        title = str(doc.get("title", ""))
        return _card(input["file_id"], title, "proposed", heading=heading, excerpt=excerpt), current

    return propose


def _edit(section):
    def run(ctx, client, token, resource, input, key, guard=None):
        file_id = input["file_id"]
        row = ctx.file(file_id, "docs")
        with ctx.watching(file_id):
            done = google.marked(client, token, file_id, key)
        if done:
            return _result(file_id, row["title"], key, _card(file_id, row["title"], "edited"))
        try:
            doc, requests, current, excerpt, heading = _plan(ctx, client, token, input, section)
        except Denied as error:
            if guard is not None and str(error) == NO_SECTION:
                raise Stale() from None  # the section was renamed or removed since the card
            raise
        if guard is not None and guard != current:
            raise Stale()
        _write(ctx, client, token, file_id, doc, requests)
        with ctx.watching(file_id):
            google.mark(client, token, file_id, key)
        title = str(doc.get("title", ""))
        made = _card(file_id, title, "edited", heading=heading, excerpt=google.bounded(excerpt))
        return _result(file_id, title, key, made)

    return run


def verify(ctx, client, token, resource, result):
    with ctx.watching(result["file_id"]):
        return google.marked(client, token, result["file_id"], result["key"])


def find_edit(ctx, client, token, resource, key, input=None):
    row = ctx.file((input or {}).get("file_id"), "docs")
    with ctx.watching(row["file_id"]):
        if not google.marked(client, token, row["file_id"], key):
            return None
    made = _card(row["file_id"], row["title"], "edited")
    return _result(row["file_id"], row["title"], key, made)


def find_created(ctx, client, token, resource, key, input=None):
    found = google.created(client, token, key)
    if found is None or (found.get("appProperties") or {}).get(google.EDIT_KEY) != key:
        return None
    title = str(found.get("name", ""))
    return _result(found["id"], title, key, _card(found["id"], title, "new"))


def _tool(name, title, description, properties, run, *, effect="write", risk="low",
          required=None, verify=None, find=None, risk_for=None, propose=None):  # fmt: skip
    return register(
        Tool(
            name="google_docs." + name,
            provider="google_docs",
            title=title,
            description=description,
            schema={
                "type": "object",
                "properties": properties,
                "required": list(properties) if required is None else required,
            },
            effect=effect,
            risk=risk,
            scopes=google.SCOPES,
            run=Bound(run),
            verify=Bound(verify) if verify else None,
            find=Bound(find) if find else None,
            risk_for=risk_for,
            propose=Bound(propose) if propose else None,
        )
    )


_tool(
    "list_files",
    "List Google Docs",
    "List the Google Docs this workspace shared with Aedrova, and the folder for new Docs.",
    {},
    list_files,
    effect="read",
)
_tool(
    "read",
    "Read Google Doc",
    "Read a shared Google Doc: its outline of headings, or one section's text.",
    {"file_id": FILE_ID, "section": SECTION},
    read,
    effect="read",
    required=["file_id"],
)
_tool(
    "create",
    "Create Google Doc",
    "Create a Google Doc in the workspace's folder for Bud files.",
    {"title": {"type": "string", "maxLength": 200}, "markdown": MARKDOWN},
    create,
    verify=verify,
    find=find_created,
)
_tool(
    "replace_section",
    "Edit Google Doc section",
    "Replace the text under one heading of a shared Google Doc. The heading stays.",
    {"file_id": FILE_ID, "section": SECTION, "markdown": MARKDOWN},
    _edit(True),
    risk="consequential",
    verify=verify,
    find=find_edit,
    risk_for=google.risk("docs"),
    propose=_propose(True),
)
_tool(
    "append",
    "Add to Google Doc",
    "Add text to the end of a shared Google Doc.",
    {"file_id": FILE_ID, "markdown": MARKDOWN},
    _edit(False),
    risk="consequential",
    verify=verify,
    find=find_edit,
    risk_for=google.risk("docs"),
    propose=_propose(False),
)
