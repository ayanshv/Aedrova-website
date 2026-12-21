"""Google Docs tools: list, read, create, replace a section, append.

Only files on the workspace's list are touched (see ``google.py``). A section is a heading
paragraph up to the next heading of the same or higher level; Bud markdown supports ``#`` to
``###`` headings, paragraphs, ``-`` bullets and ``**bold**``. Edits to picked files wait for
approval: the card shows the whole change, images and tables included, and its guard (a hash
of the section's whole structure) makes the write stop with ``Stale`` when the section changed
after the preview.
"""

import json
import re
from dataclasses import dataclass, field

from aedrova_site.bud_tools import google
from aedrova_site.bud_tools.google import CAP_TEXT
from aedrova_site.bud_tools.registry import Stale
from aedrova_site.store import Denied

API = "https://docs.googleapis.com/v1/documents/"
MIME = "application/vnd.google-apps.document"
META = "Google Docs"  # Drive reports no page count
MAX_MARKDOWN = 50000
BULLETS = "BULLET_DISC_CIRCLE_SQUARE"
NO_SECTION = "That section isn't in the document. Read the outline and use a heading from it."
EMPTY = "Add some text to write."
TABLES = "Bud can't make that change between these tables. Make it in Google Docs."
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
    raw: dict = field(default_factory=dict, compare=False)  # the body element as Google sent it

    def line(self):
        if self.level:
            return "#" * self.level + " " + self.text
        return ("- " if self.bullet else "") + self.text


# What a card shows for content that is not plain text, so an approval names everything a
# replacement deletes.
OBJECTS = {
    "inlineObjectElement": "[image]",
    "horizontalRule": "[line]",
    "pageBreak": "[page break]",
    "columnBreak": "[column break]",
    "footnoteReference": "[footnote]",
    "equation": "[equation]",
}


def _element(e):
    if not isinstance(e, dict):
        return ""
    if "textRun" in e:
        return str((e["textRun"] or {}).get("content", ""))
    if "autoText" in e:
        return ""
    if "richLink" in e:
        title = ((e["richLink"] or {}).get("richLinkProperties") or {}).get("title")
        return str(title) if title else "[link]"
    if "person" in e:
        props = (e["person"] or {}).get("personProperties") or {}
        return str(props.get("name") or props.get("email") or "[person]")
    return next((label for kind, label in OBJECTS.items() if kind in e), "[item]")


def _text(paragraph):
    content = "".join(_element(e) for e in paragraph.get("elements") or ())
    return content.removesuffix("\n").replace("\x0b", " ").replace("\n", " ")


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
    text = " / ".join(r for r in rows if r.strip(" |"))
    return "[table]" + (" " + text if text else "")


def paragraphs(doc):
    """The body's elements with their Docs indices: paragraphs, and a table, table of
    contents or section break as one line each."""
    result = []
    for item in (doc.get("body") or {}).get("content") or ():
        if not isinstance(item, dict) or "startIndex" not in item:
            continue  # the section break that opens every body has no start index
        level, bullet = 0, False
        if "paragraph" in item:
            p = item["paragraph"]
            text, level, bullet = _text(p), _level(p), "bullet" in p
        elif "table" in item:
            text = _table(item["table"])
        elif "tableOfContents" in item:
            text = "[table of contents]"
        elif "sectionBreak" in item:
            text = "[section break]"
        else:
            text = "[item]"
        result.append(Paragraph(level, text, bullet, item["startIndex"], item["endIndex"], item))
    if not result:
        raise Denied("Unsupported Google response.")
    return result


def _plain(value):
    """An element without its indices, which shift when text before it changes."""
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items() if k not in {"startIndex", "endIndex"}}
    if isinstance(value, list):
        return [_plain(v) for v in value]
    return value


def _guard(items):
    """A hash of the elements' full structure: text, styles, images, tables and their ids."""
    return google.guard(json.dumps([_plain(p.raw) for p in items], sort_keys=True))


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


def _rewrite(items, i, j, new):
    """Requests that delete the whole section body and insert ``new`` in its place."""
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


def _cleared(at):
    """Requests that make the emptied paragraph at ``at`` a plain one."""
    span = {"startIndex": at, "endIndex": at + 1}
    return [
        {
            "updateParagraphStyle": {
                "range": span,
                "paragraphStyle": {"namedStyleType": "NORMAL_TEXT"},
                "fields": "namedStyleType",
            }
        },
        {"deleteParagraphBullets": {"range": span}},
    ]


def _replace_requests(items, i, j, new):
    """Requests that make the section body read ``new``, rewriting only the lines the card
    marks removed or added: unchanged paragraphs keep their links, styles and comments.

    Edits run from the end of the section backwards, so every index read from the fetched
    doc stays valid. Two newlines are never deleted: the body's last one, and one right before
    a table, table of contents or section break that stays; that paragraph is emptied and
    takes the inserted text instead."""
    lines = [p for p in items[i + 1 : j] if p.level or p.text.strip()]
    ops = google.diff([p.line() for p in lines], [b.line() for b in new])
    if not any(op == "equal" for op, *_ in ops):
        return _rewrite(items, i, j, new)
    limit = items[-1].end - 1  # the body's last newline
    starts, ends = {p.start: p for p in items}, {p.end: p for p in items}

    def fixed(at):  # text can't end right before this index without merging into it
        after = starts.get(at)
        return at > limit or (after is not None and "paragraph" not in after.raw)

    def place(at, added, before_fixed):
        """Insert ``added`` at ``at``; before a table or the body's end, into the end of the
        paragraph before it, which must be a paragraph and not a table."""
        if not before_fixed:
            return _insert(at, added)
        if not added:
            return []
        if "paragraph" not in ends[at].raw:
            raise Denied(TABLES)
        return _insert(at - 1, added, opening=True, closing=False)

    requests = []
    for op, a, b, c, d in reversed(ops):
        if op == "equal":
            continue
        added = new[c:d]
        if a == b:  # only added lines: insert them before line a, or after the last line
            at = lines[a].start if a < len(lines) else lines[a - 1].end
            requests += place(at, added, fixed(at))
            continue
        start, end = lines[a].start, lines[b - 1].end
        if not fixed(end):
            requests.append(
                {"deleteContentRange": {"range": {"startIndex": start, "endIndex": end}}}
            )
            requests += _insert(start, added)
        elif "paragraph" in lines[b - 1].raw:  # keep its newline: empty it, then fill it
            if start < end - 1:
                requests.append(
                    {"deleteContentRange": {"range": {"startIndex": start, "endIndex": end - 1}}}
                )
            requests += _insert(start, added, closing=False) if added else _cleared(start)
        else:  # a table (or the like) before another: delete it whole, after a paragraph
            if "paragraph" not in ends[start].raw:
                raise Denied(TABLES)
            requests.append(
                {"deleteContentRange": {"range": {"startIndex": start, "endIndex": end}}}
            )
            requests += place(start, added, True)
    return requests


def _write(ctx, client, token, file_id, doc, requests):
    url = API + file_id + ":batchUpdate"
    google.batch(ctx, client, token, url, file_id, doc["revisionId"], requests)


# ---------------------------------------------------------------- tools


def _result(file_id, title, key, made):
    return {"file_id": file_id, "url": _url(file_id), "title": title, "key": key, "card": made}


def _card(file_id, title, kind, **parts):
    return google.card("docs", file_id, title, _url(file_id), META, kind, **parts)


list_files = google.listing("docs")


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


def _empty(items):
    """True for a new document: one empty paragraph and nothing else."""
    return len(items) == 1 and not items[0].text and not items[0].level


def create(ctx, client, token, resource, input, key):
    title = input["title"].strip() or "Untitled"
    new = blocks(input["markdown"])
    file_id, done = google.made(ctx, client, token, key, title, MIME, "docs")
    made = _card(file_id, title, "new")
    if done:
        return _result(file_id, title, key, made)
    doc = _get(ctx, client, token, file_id)
    items = paragraphs(doc)
    if _empty(items):  # a doc with content was filled before a crash
        _write(ctx, client, token, file_id, doc, _append_requests(items, new))
    with ctx.watching(file_id):
        google.mark(client, token, file_id, key)
    return _result(file_id, title, key, made)


def _plan(doc, input, section):
    """(requests, guard, excerpt, heading) for one edit of a fetched doc."""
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
    excerpt = google.marks(old, [b.line() for b in new])
    return requests, _guard(items[i:j]), excerpt, heading


def _propose(section):
    def propose(ctx, client, token, resource, input):
        ctx.file(input["file_id"], "docs")
        doc = _get(ctx, client, token, input["file_id"])
        _, current, excerpt, heading = _plan(doc, input, section)
        google.approvable(excerpt)
        title = str(doc.get("title", ""))
        return _card(input["file_id"], title, "proposed", heading=heading, excerpt=excerpt), current

    return propose


def _landed(doc, input, section):
    """True when the doc shows this change made: the section holds exactly the new text, or
    the document ends with the appended text."""
    items, new = paragraphs(doc), [b.line() for b in blocks(input["markdown"])]
    if section:
        try:
            i, j = _section(items, input["section"])
        except Denied:
            return False
        return _lines(items[i + 1 : j]) == new
    return bool(new) and _lines(items)[-len(new) :] == new


def _settled(ctx, client, token, row, key, input, section, *, resume=False):
    """The doc when this key's write still has to be made, else the finished result."""
    file_id = row["file_id"]
    doc = google.settled(
        ctx, client, token, file_id, key,
        lambda: _get(ctx, client, token, file_id),
        lambda found: _landed(found, input, section),
        resume=resume,
    )  # fmt: skip
    if doc is None:
        return None, _result(file_id, row["title"], key, _card(file_id, row["title"], "edited"))
    return doc, None


def _edit(section):
    def run(ctx, client, token, resource, input, key, guard=None):
        file_id = input["file_id"]
        row = ctx.file(file_id, "docs")
        doc, finished = _settled(ctx, client, token, row, key, input, section)
        if finished is not None:
            return finished
        try:
            requests, current, excerpt, heading = _plan(doc, input, section)
        except Denied as error:
            if guard is not None and str(error) == NO_SECTION:
                raise Stale() from None  # the section was renamed or removed since the card
            raise
        if guard is not None and guard != current:
            raise Stale()
        google.commit(ctx, client, token, file_id, key, doc["revisionId"],
                      lambda: _write(ctx, client, token, file_id, doc, requests))  # fmt: skip
        title = str(doc.get("title", ""))
        made = _card(file_id, title, "edited", heading=heading, excerpt=google.bounded(excerpt))
        return _result(file_id, title, key, made)

    return run


verify = google.verify


def _find(section):
    def find(ctx, client, token, resource, key, input=None):
        """The finished result when this key's write landed (marking it done), else None."""
        row = ctx.file((input or {}).get("file_id"), "docs")
        return _settled(ctx, client, token, row, key, input, section, resume=True)[1]

    return find


def find_created(ctx, client, token, resource, key, input=None):
    """The doc this key created, once it holds its content (marking it done), else None."""
    found = google.created(client, token, key)
    if found is None:
        return None
    file_id, title = found["id"], str(found.get("name", ""))
    if (found.get("appProperties") or {}).get(google.EDIT_KEY) != key:
        if _empty(paragraphs(_get(ctx, client, token, file_id))):
            return None
        with ctx.watching(file_id):
            google.mark(client, token, file_id, key)
    return _result(file_id, title, key, _card(file_id, title, "new"))


def _tool(name, title, description, properties, run, **options):
    return google.tool("google_docs", name, title, description, properties, run, **options)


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
    find=_find(True),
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
    find=_find(False),
    risk_for=google.risk("docs"),
    propose=_propose(False),
)
