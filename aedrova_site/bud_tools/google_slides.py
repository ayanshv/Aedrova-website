"""Google Slides tools: list, read, create a deck, rewrite one slide, add slides at the end.

Only files on the workspace's list are touched (see ``google.py``). A slide is read as its
title placeholder, its body placeholder (the subtitle on a title slide) and everything else on
it. ``update_slide`` changes only the title and body placeholders' text; everything else on
the slide stays. The approval card shows the old and new title and body text, and its guard (a
hash of the whole slide's elements, ids and text) makes the write stop with ``Stale`` when
anything on the slide changed after the preview. Slides a write adds (a new deck's included)
get object ids made from the write's key, so a retry can see whether they landed.
"""

import hashlib
import json
from dataclasses import dataclass

from aedrova_site.bud_tools import google
from aedrova_site.bud_tools.google import CAP_TEXT
from aedrova_site.bud_tools.registry import Stale
from aedrova_site.store import Denied

API = "https://slides.googleapis.com/v1/presentations/"
MIME = "application/vnd.google-apps.presentation"
MAX_SLIDES = 30
BULLETS = "BULLET_DISC_CIRCLE_SQUARE"
TITLES = ("TITLE", "CENTERED_TITLE")
BODIES = ("BODY", "SUBTITLE")
NO_SLIDE = "That slide isn't in the deck. Read the deck and use a slide number from it."
NO_PLACEHOLDER = "That slide has no title and text box to fill. Add new slides instead."
SLIDE_COUNT = "Give 1 to 30 slides."
CHANGED = "Someone changed the new deck before Bud filled it, so Bud left it as it is."
FILE_ID = {"type": "string", "maxLength": 200, "description": "Google Slides file id"}
TITLE = {"type": "string", "maxLength": 300}
BULLET_LIST = {
    "type": "array",
    "maxItems": 50,
    "items": {"type": "string", "maxLength": 1000},
    "description": "One line per bullet",
}
SLIDES = {
    "type": "array",
    "maxItems": MAX_SLIDES,
    "items": {
        "type": "object",
        "properties": {"title": TITLE, "bullets": BULLET_LIST},
        "required": ["title", "bullets"],
    },
    "description": "1 to 30 slides, each a title and bullets",
}
# What a slide shows for an element without text of its own, so an approval names everything
# an update removes.
OBJECTS = {
    "image": "[image]",
    "video": "[video]",
    "sheetsChart": "[chart]",
    "line": "[line]",
    "wordArt": "[word art]",
    "speakerSpotlight": "[camera]",
    "elementGroup": "[group]",
}


def _url(file_id):
    return "https://docs.google.com/presentation/d/" + file_id + "/edit"


# ---------------------------------------------------------------- reading a deck


def _text_lines(text):
    content = "".join(
        str((e.get("textRun") or {}).get("content", ""))
        for e in (text or {}).get("textElements") or ()
        if isinstance(e, dict)
    )
    return [line.replace("\x0b", " ").strip() for line in content.split("\n") if line.strip()]


def _kind(element):
    return next((k for k in ("shape", "table", *OBJECTS) if k in element), "item")


def _lines(element):
    """What the element shows, one line per paragraph; a label for content without text."""
    kind = _kind(element)
    if kind == "shape":
        body = element["shape"] or {}
        lines = _text_lines(body.get("text"))
        return lines if lines or "placeholder" in body else ["[shape]"]
    if kind == "table":
        rows = [
            " | ".join(" ".join(_text_lines(c.get("text"))) for c in r.get("tableCells") or ())
            for r in (element["table"] or {}).get("tableRows") or ()
        ]
        text = " / ".join(r for r in rows if r.strip(" |"))
        return ["[table]" + (" " + text if text else "")]
    if kind == "elementGroup":
        children = (element["elementGroup"] or {}).get("children") or ()
        return ["[group]"] + [line for c in children if isinstance(c, dict) for line in _lines(c)]
    return [OBJECTS.get(kind, "[item]")]


def _structure(element):
    """The element as the guard sees it: kind, id, placeholder and text, never its position
    or Google's short-lived image links."""
    kind = _kind(element)
    placeholder = ((element.get("shape") or {}).get("placeholder") or {}).get("type")
    children = (element.get("elementGroup") or {}).get("children") or ()
    return {
        "id": element.get("objectId"),
        "kind": kind,
        "placeholder": placeholder,
        "text": _lines(element),
        "children": [_structure(c) for c in children if isinstance(c, dict)],
    }


@dataclass(frozen=True)
class Slide:
    id: str
    title: dict | None  # the title placeholder element
    body: dict | None  # the body placeholder (the subtitle on a title slide)
    others: tuple  # every other element
    guard: str

    def heading(self):
        return " ".join(_lines(self.title)) if self.title else ""

    def bullets(self):
        return _lines(self.body) if self.body else []

    def rest(self):
        return [line for e in self.others for line in _lines(e)]


def _placeholder(element, kinds):
    found = ((element.get("shape") or {}).get("placeholder") or {}).get("type")
    return found in kinds


def slides(deck):
    result = []
    for page in deck.get("slides") or ():
        if not isinstance(page, dict) or not isinstance(page.get("objectId"), str):
            raise Denied("Unsupported Google response.")
        elements = [e for e in page.get("pageElements") or () if isinstance(e, dict)]
        title = next((e for e in elements if _placeholder(e, TITLES)), None)
        body = next((e for e in elements if _placeholder(e, BODIES)), None)
        others = tuple(e for e in elements if e is not title and e is not body)
        raw = {"id": page["objectId"], "elements": [_structure(e) for e in elements]}
        guard = google.guard(json.dumps(raw, sort_keys=True))
        result.append(Slide(page["objectId"], title, body, others, guard))
    return result


def _get(ctx, client, token, file_id):
    with ctx.watching(file_id):
        return google.call(client, token, "GET", API + google.path(file_id))


def _untouched(items):
    """True for a deck as Drive makes it: one slide, no text, nothing but empty placeholders."""
    return len(items) == 1 and not (items[0].heading() or items[0].bullets() or items[0].rest())


def _filled(items, key):
    """True when this key's slides are in the deck (a batch lands whole or not at all)."""
    return _object(key, 0) in {s.id for s in items}


# ---------------------------------------------------------------- writing slides


def _one_line(text):
    return " ".join(str(text).replace("\0", "").split())


def _specs(items):
    """[(title, bullets)] from the tool input, blank bullets dropped."""
    if not 1 <= len(items) <= MAX_SLIDES:
        raise Denied(SLIDE_COUNT)
    return [
        (_one_line(s["title"]), [_one_line(b) for b in s["bullets"] if _one_line(b)]) for s in items
    ]


def _object(key, n):
    """The object id of this key's n-th added slide: unique to the write, so a retry can see
    whether it landed."""
    return "aed_" + hashlib.sha256(google.checked_key(key).encode()).hexdigest()[:16] + "_" + str(n)


def _fill(element, lines, *, bullets):
    """Requests that replace a placeholder's text with ``lines``."""
    object_id = element["objectId"] if isinstance(element, dict) else element
    requests = []
    runs = ((element.get("shape") or {}).get("text") or {}) if isinstance(element, dict) else {}
    if any(
        (e.get("textRun") or {}).get("content", "").strip("\n")
        for e in runs.get("textElements") or ()
    ):
        requests.append({"deleteText": {"objectId": object_id, "textRange": {"type": "ALL"}}})
    text = "\n".join(lines)
    if text:
        requests.append({"insertText": {"objectId": object_id, "insertionIndex": 0, "text": text}})
        if bullets:
            requests.append(
                {"createParagraphBullets": {"objectId": object_id, "textRange": {"type": "ALL"},
                                            "bulletPreset": BULLETS}}
            )  # fmt: skip
    return requests


def _paragraphs(element):
    """([(start, end, line)] for each paragraph with text, the text's length) in UTF-16
    units, or None when the text holds more than plain runs (a slide number, for one)."""
    runs = ((element.get("shape") or {}).get("text") or {}).get("textElements") or ()
    content = ""
    for e in runs:
        if not isinstance(e, dict) or "paragraphMarker" in e:
            continue
        if "textRun" not in e or e.get("startIndex", 0) != google.u16(content):
            return None
        content += str((e["textRun"] or {}).get("content", ""))
    if not content.endswith("\n"):
        return None
    result, at = [], 0
    for text in content[:-1].split("\n"):
        end = at + google.u16(text) + 1
        line = text.replace("\x0b", " ").strip()
        if line:
            result.append((at, end, line))
        at = end
    return result, at


def _shifted(ops, old, new):
    """The body's opcodes from the card's diff of title-prefixed lists: ``old`` and ``new``
    say whether each list starts with a title line, which is dropped."""
    result = []
    for op, a, b, c, d in ops:
        a, b, c, d = max(a - old, 0), max(b - old, 0), max(c - new, 0), max(d - new, 0)
        if a < b or c < d:
            result.append((op if op == "equal" else "replace", a, b, c, d))
    return result


def _edited(element, old, lines, ops, *, bullets):
    """Requests that make a placeholder read ``lines``, following ``ops`` (the card's diff), so
    the paragraphs the card shows unchanged keep their links and text styles. Edits run from
    the end backwards so indices stay valid; the text's last newline is never deleted."""
    found = _paragraphs(element)
    if found is None or [p[2] for p in found[0]] != old or not any(o[0] == "equal" for o in ops):
        return _fill(element, lines, bullets=bullets)
    paragraphs, size = found
    object_id, requests = element["objectId"], []

    def insert(at, text):
        requests.append({"insertText": {"objectId": object_id, "insertionIndex": at,
                                        "text": text}})  # fmt: skip
        if bullets:
            span = {"type": "FIXED_RANGE", "startIndex": at, "endIndex": at + google.u16(text)}
            requests.append({"createParagraphBullets": {"objectId": object_id, "textRange": span,
                                                        "bulletPreset": BULLETS}})  # fmt: skip

    def delete(start, end):
        span = {"type": "FIXED_RANGE", "startIndex": start, "endIndex": end}
        requests.append({"deleteText": {"objectId": object_id, "textRange": span}})

    for op, a, b, c, d in reversed(ops):
        if op == "equal":
            continue
        added = "\n".join(lines[c:d])
        if a == b:  # only added lines: before line a, or after the last line
            if a < len(paragraphs):
                insert(paragraphs[a][0], added + "\n")
            elif paragraphs[-1][1] < size:  # before the blank lines that end the text
                insert(paragraphs[-1][1], added + "\n")
            else:
                insert(size - 1, "\n" + added)
            continue
        start, end = paragraphs[a][0], paragraphs[b - 1][1]
        if end < size:
            delete(start, end)
            if added:
                insert(start, added + "\n")
        elif added:  # the removed lines end the text: keep its last newline
            delete(start, size - 1)
            insert(start, added)
        else:  # join what stays before them to the last newline
            delete(paragraphs[a - 1][1] - 1, size - 1)
    return requests


def _added(key, at, specs, *, title_first):
    """Requests that add the slides at index ``at``; with ``title_first`` the first one uses
    the title slide layout."""
    requests = []
    for n, (title, bullets) in enumerate(specs):
        sid = _object(key, n)
        cover = title_first and n == 0
        kinds = ("CENTERED_TITLE", "SUBTITLE") if cover else ("TITLE", "BODY")
        mappings = [
            {"layoutPlaceholder": {"type": kind, "index": 0}, "objectId": sid + suffix}
            for kind, suffix in zip(kinds, ("_t", "_b"), strict=True)
        ]
        layout = {"predefinedLayout": "TITLE" if cover else "TITLE_AND_BODY"}
        requests.append(
            {"createSlide": {"objectId": sid, "insertionIndex": at + n,
                             "slideLayoutReference": layout, "placeholderIdMappings": mappings}}
        )  # fmt: skip
        requests += _fill(sid + "_t", [title] if title else [], bullets=False)
        requests += _fill(sid + "_b", bullets, bullets=not cover)
    return requests


def _write(ctx, client, token, file_id, deck, requests):
    url = API + file_id + ":batchUpdate"
    google.batch(ctx, client, token, url, file_id, deck["revisionId"], requests)


# ---------------------------------------------------------------- cards


def changed_meta(numbers):
    names = [str(n) for n in numbers]
    if len(names) == 1:
        return "Slide " + names[0] + " changed"
    return "Slides " + ", ".join(names[:-1]) + " and " + names[-1] + " changed"


def _card(file_id, title, kind, count, changed=None, slide=None):
    if changed is None:
        meta = str(count) + (" slide" if count == 1 else " slides")
    else:
        meta = changed_meta(changed)
    return google.card("slides", file_id, title, _url(file_id), meta, kind,
                       slides=count, changed=changed, slide=slide)  # fmt: skip


def _result(file_id, title, key, made):
    return {"file_id": file_id, "url": _url(file_id), "title": title, "key": key, "card": made}


# ---------------------------------------------------------------- tools


list_files = google.listing("slides")
verify = google.verify


def read(ctx, client, token, resource, input, key):
    file_id = input["file_id"]
    ctx.file(file_id, "slides")
    deck = _get(ctx, client, token, file_id)
    result, used = [], 0
    for n, s in enumerate(slides(deck), 1):
        title, text = s.heading(), "\n".join(s.bullets() + s.rest())
        left = CAP_TEXT - used
        if len(title) + len(text) > left:
            title = title[:left]
            result.append({"slide": n, "title": title, "text": text[: left - len(title)]})
            return {"title": str(deck.get("title", "")), "slides": result, "truncated": True}
        used += len(title) + len(text)
        result.append({"slide": n, "title": title, "text": text})
    return {"title": str(deck.get("title", "")), "slides": result}


def create(ctx, client, token, resource, input, key):
    specs = _specs(input["slides"])
    title = input["title"].strip() or "Untitled"
    file_id, done = google.made(ctx, client, token, key, title, MIME, "slides")
    made = _card(file_id, title, "new", len(specs))
    if done:
        return _result(file_id, title, key, made)
    deck = _get(ctx, client, token, file_id)
    items = slides(deck)
    if not _filled(items, key):  # else it was filled before a crash
        if not _untouched(items):
            raise Denied(CHANGED)  # someone worked in it first: fill and delete nothing
        requests = _added(key, 0, specs, title_first=True)
        requests.append({"deleteObject": {"objectId": items[0].id}})  # Drive's empty slide
        _write(ctx, client, token, file_id, deck, requests)
    with ctx.watching(file_id):
        google.mark(client, token, file_id, key)
    return _result(file_id, title, key, made)


def find_created(ctx, client, token, resource, key, input=None):
    """The deck this key created, once it holds its slides (marking it done), else None."""
    found = google.created(client, token, key)
    if found is None:
        return None
    file_id, title = found["id"], str(found.get("name", ""))
    items = slides(_get(ctx, client, token, file_id))
    if (found.get("appProperties") or {}).get(google.EDIT_KEY) != key:
        if not _filled(items, key):
            return None
        with ctx.watching(file_id):
            google.mark(client, token, file_id, key)
    return _result(file_id, title, key, _card(file_id, title, "new", len(items)))


@dataclass(frozen=True)
class Plan:
    requests: list
    guard: str
    changed: list
    count: int  # slides after the change
    slide: dict  # the card's view of the change: a title and marked lines


def _update(deck, input, key):
    items = slides(deck)
    n = input["slide"]
    if not 1 <= n <= len(items):
        raise Denied(NO_SLIDE)
    s = items[n - 1]
    title, bullets = _one_line(input["title"]), [_one_line(b) for b in input["bullets"]]
    bullets = [b for b in bullets if b]
    if (title and s.title is None) or (bullets and s.body is None):
        raise Denied(NO_PLACEHOLDER)
    # Titles take part in the diff as lines marked with a NUL, so a renamed slide shows the
    # old and new title next to its unchanged bullets; an unchanged title is left out.
    old = ["\0" + s.heading()] if s.heading() else []
    new = ["\0" + title] if title else []
    marks = [
        {"text": m["text"].removeprefix("\0"), "mark": m["mark"]}
        for m in google.marks(old + s.bullets(), new + bullets)
        if not (m["text"].startswith("\0") and m["mark"] == "same")
    ]
    requests = []  # only the two placeholders' text changes; nothing else on the slide
    if s.title is not None and s.heading() != title:
        requests += _fill(s.title, [title] if title else [], bullets=False)
    if s.body is not None and s.bullets() != bullets:
        ops = _shifted(google.diff(old + s.bullets(), new + bullets), len(old), len(new))
        requests += _edited(s.body, s.bullets(), bullets, ops,
                            bullets=_placeholder(s.body, ("BODY",)))  # fmt: skip
    return Plan(requests, s.guard, [n], len(items), {"title": title, "bullets": marks})


def _add(deck, input, key):
    items, specs = slides(deck), _specs(input["slides"])
    at = len(items)
    lines = specs[0][1] + [line for title, bullets in specs[1:] for line in [title, *bullets]]
    guard = google.guard(json.dumps([s.id for s in items]))
    changed = list(range(at + 1, at + len(specs) + 1))
    slide = {"title": specs[0][0], "bullets": google.marks([], [x for x in lines if x])}
    return Plan(_added(key, at, specs, title_first=False), guard, changed, at + len(specs), slide)


def _landed_update(deck, input, key):
    items, n = slides(deck), input["slide"]
    if not 1 <= n <= len(items):
        return False
    s = items[n - 1]
    bullets = [b for b in (_one_line(x) for x in input["bullets"]) if b]
    return s.heading() == _one_line(input["title"]) and s.bullets() == bullets


def _landed_add(deck, input, key):
    ids = {s.id for s in slides(deck)}
    return all(_object(key, n) in ids for n in range(len(input["slides"])))


PREVIEW = "preview"  # the key a proposal plans with; its requests are never sent
EDITS = {"update": (_update, _landed_update), "add": (_add, _landed_add)}


def _propose(edit):
    def propose(ctx, client, token, resource, input):
        ctx.file(input["file_id"], "slides")
        deck = _get(ctx, client, token, input["file_id"])
        plan = EDITS[edit][0](deck, input, PREVIEW)
        google.approvable(plan.slide["bullets"])
        title = str(deck.get("title", ""))
        made = _card(input["file_id"], title, "proposed", plan.count, plan.changed, plan.slide)
        return made, plan.guard

    return propose


def _settled(ctx, client, token, row, key, input, edit, *, resume=False):
    """The deck when this key's write still has to be made, else the finished result."""
    file_id = row["file_id"]
    deck = google.settled(
        ctx, client, token, file_id, key,
        lambda: _get(ctx, client, token, file_id),
        lambda found: EDITS[edit][1](found, input, key),
        resume=resume,
    )  # fmt: skip
    if deck is not None:
        return deck, None
    items = slides(_get(ctx, client, token, file_id))
    if edit == "update":
        changed = [input["slide"]]
    else:
        ids = [s.id for s in items]
        ours = (_object(key, n) for n in range(len(input["slides"])))
        changed = [ids.index(i) + 1 for i in ours if i in ids]
    made = _card(file_id, row["title"], "edited", len(items), changed or None)
    return None, _result(file_id, row["title"], key, made)


def _edit(edit):
    def run(ctx, client, token, resource, input, key, guard=None):
        file_id = input["file_id"]
        row = ctx.file(file_id, "slides")
        deck, finished = _settled(ctx, client, token, row, key, input, edit)
        if finished is not None:
            return finished
        try:
            plan = EDITS[edit][0](deck, input, key)
        except Denied as error:
            if guard is not None and str(error) in {NO_SLIDE, NO_PLACEHOLDER}:
                raise Stale() from None  # the slide was removed or replaced since the card
            raise
        if guard is not None and guard != plan.guard:
            raise Stale()
        google.commit(ctx, client, token, file_id, key, deck["revisionId"],
                      lambda: _write(ctx, client, token, file_id, deck, plan.requests))  # fmt: skip
        title = str(deck.get("title", ""))
        made = _card(file_id, title, "edited", plan.count, plan.changed)
        return _result(file_id, title, key, made)

    return run


def _find(edit):
    def find(ctx, client, token, resource, key, input=None):
        """The finished result when this key's write landed (marking it done), else None."""
        row = ctx.file((input or {}).get("file_id"), "slides")
        return _settled(ctx, client, token, row, key, input, edit, resume=True)[1]

    return find


def _tool(name, title, description, properties, run, **options):
    return google.tool("google_slides", name, title, description, properties, run, **options)


_tool(
    "list_files",
    "List Google Slides decks",
    "List the Google Slides decks this workspace shared with Aedrova, and the folder for new"
    " decks.",
    {},
    list_files,
    effect="read",
)
_tool(
    "read",
    "Read Google Slides deck",
    "Read a shared Google Slides deck: each slide's number, title and text.",
    {"file_id": FILE_ID},
    read,
    effect="read",
)
_tool(
    "create",
    "Create Google Slides deck",
    "Create a Google Slides deck in the workspace's folder for Bud files. The first slide is"
    " the title slide; its bullets become the subtitle.",
    {"title": TITLE, "slides": SLIDES},
    create,
    verify=verify,
    find=find_created,
)
_tool(
    "update_slide",
    "Edit Google Slides slide",
    "Rewrite one slide of a shared Google Slides deck so it holds this title and these"
    " bullets. Only the title and body text change; images and other items stay.",
    {"file_id": FILE_ID, "slide": {"type": "integer", "minimum": 1, "maximum": 1000},
     "title": TITLE, "bullets": BULLET_LIST},
    _edit("update"),
    risk="consequential",
    verify=verify,
    find=_find("update"),
    risk_for=google.risk("slides"),
    propose=_propose("update"),
)  # fmt: skip
_tool(
    "add_slides",
    "Add Google Slides slides",
    "Add slides, each a title and bullets, to the end of a shared Google Slides deck.",
    {"file_id": FILE_ID, "slides": SLIDES},
    _edit("add"),
    risk="consequential",
    verify=verify,
    find=_find("add"),
    risk_for=google.risk("slides"),
    propose=_propose("add"),
)
