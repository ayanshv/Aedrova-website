"""Google Sheets tools: list, read a range, create a sheet with a header row, add rows at the
end of a sheet, and change a block of cells.

Only files on the workspace's list are touched (see ``google.py``). A change writes only the
cells whose value it changes, each on its own, and the approval card shows each of them
with its old and new value (a formula as its formula text). Its guard is a hash of exactly
those cells' current values and formulas (an append's are its empty target cells, so a row
added below the data after the card moves the target and changes the guard).

Sheets has no conditional write, so the guard is checked again right before the write, after
the pending marker is set. The marker's version is that guard. Every write, a new sheet's fill
included, is one atomic spreadsheets.batchUpdate that also sets developer metadata made from
the key, so a retry knows from the key, not from the cells (which Sheets reformats as it parses
what was typed), whether the write landed.
"""

import hashlib
import json
import math
import re
from dataclasses import dataclass
from urllib.parse import quote, urlencode

from aedrova_site.bud_tools import google
from aedrova_site.bud_tools.google import CAP_CELLS
from aedrova_site.bud_tools.registry import Stale
from aedrova_site.store import Denied

API = "https://sheets.googleapis.com/v4/spreadsheets/"
MIME = "application/vnd.google-apps.spreadsheet"
META = "Google Sheets"
FILL_KEY = "aedrova_fill"
WRITE_KEY = "aedrova_write"
BOOK = (
    "properties.title,sheets.properties(sheetId,title,index,gridProperties(rowCount,columnCount)),"
    "developerMetadata"
)
TOO_LARGE = "That change is too large to approve at once. Split it into smaller edits."
NO_SHEET = "That sheet isn't in the spreadsheet. Read it and use a sheet name from it."
BAD_RANGE = "Give a range like Sheet1!B2:D5."
NO_FIT = "Give values that fit the range."
NO_CHANGE = "Those cells already hold these values."
EMPTY = "Add some values to write."
CHANGED = "Someone changed the new sheet before Bud filled it, so Bud left it as it is."
FILE_ID = {"type": "string", "maxLength": 200, "description": "Google Sheets file id"}
RANGE = {"type": "string", "maxLength": 200, "description": "A1 range, for example Sheet1!B2:D5"}
VALUE = {"type": "string", "maxLength": 50000}
ROWS = {
    "type": "array",
    "maxItems": 500,
    "items": {"type": "array", "maxItems": 200, "items": VALUE},
    "description": "Rows of cell values, as a person would type them (a formula starts with =)",
}
CELL = r"([A-Za-z]{1,3})([1-9][0-9]{0,6})"
A1 = re.compile(r"(?:('(?:[^']|'')+'|[^'!]+)!)?" + CELL + "(?::" + CELL + ")?")


def _url(file_id):
    return "https://docs.google.com/spreadsheets/d/" + file_id + "/edit"


# ---------------------------------------------------------------- A1 notation


def _col(letters):
    n = 0
    for ch in letters.upper():
        n = n * 26 + ord(ch) - 64
    return n - 1


def _cell(col, row):
    """The A1 name of a 0-based column and 1-based row."""
    letters, n = "", col + 1
    while n:
        n, r = divmod(n - 1, 26)
        letters = chr(65 + r) + letters
    return letters + str(row)


def _quote(sheet):
    return "'" + sheet.replace("'", "''") + "'"


def _parse(text):
    """(sheet or None, (col, row) of the top left, (col, row) of the bottom right or None)."""
    found = A1.fullmatch(text.strip())
    if found is None:
        raise Denied(BAD_RANGE)
    sheet = found[1]
    if sheet and sheet.startswith("'"):
        sheet = sheet[1:-1].replace("''", "'")
    start = (_col(found[2]), int(found[3]))
    end = (_col(found[4]), int(found[5])) if found[4] else None
    if end and (end[0] < start[0] or end[1] < start[1]):
        raise Denied(BAD_RANGE)
    return sheet, start, end


# ---------------------------------------------------------------- reading a spreadsheet


def _book(ctx, client, token, file_id):
    url = API + google.path(file_id) + "?" + urlencode({"fields": BOOK})
    with ctx.watching(file_id):
        return google.call(client, token, "GET", url)


def _values(ctx, client, token, file_id, a1, render="FORMULA"):
    url = API + google.path(file_id) + "/values/" + quote(a1, safe="")
    with ctx.watching(file_id):
        found = google.call(
            client, token, "GET", url + "?" + urlencode({"valueRenderOption": render})
        )
    rows = found.get("values") or []
    if not isinstance(rows, list) or not all(isinstance(r, list) for r in rows):
        raise Denied("Unsupported Google response.")
    return found, rows


def _sheets(book):
    items = sorted(
        (s.get("properties") or {} for s in book.get("sheets") or () if isinstance(s, dict)),
        key=lambda p: p.get("index", 0),
    )
    return [p for p in items if isinstance(p.get("title"), str)]


def _sheet(book, name):
    """The sheet's title: the named one, or the first when no name is given."""
    titles = [p["title"] for p in _sheets(book)]
    if name is None and titles:
        return titles[0]
    if name not in titles:
        raise Denied(NO_SHEET)
    return name


def _title(book):
    return str((book.get("properties") or {}).get("title", ""))


def _text(value):
    """A cell as the card shows it: its formula text, else its value."""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return "" if value is None else str(value)


def _number(text):
    text = text.strip().replace(",", "").lstrip("$€£¥")
    scale = 1
    if text.endswith("%"):
        text, scale = text[:-1], 100
    try:
        return float(text) / scale
    except ValueError:
        return None


def _same(found, new):
    """True when a cell holding ``found`` (as Sheets reads it with formulas) already shows what
    typing ``new`` would put there."""
    if found is None or found == "":
        return new == ""
    if isinstance(found, bool):
        return new.strip().upper() == _text(found)
    if isinstance(found, (int, float)):
        number = _number(new)
        return number is not None and math.isclose(number, found, rel_tol=1e-12, abs_tol=1e-12)
    if str(found).startswith("=") and new.startswith("="):
        return _formula(str(found)) == _formula(new)
    return str(found) == new


def _formula(text):
    """A formula with case and spaces ignored outside its quoted text, which stays exact."""
    parts = text.split('"')
    return '"'.join(p if i % 2 else "".join(p.split()).casefold() for i, p in enumerate(parts))


# ---------------------------------------------------------------- planning a change


@dataclass(frozen=True)
class Plan:
    title: str  # the spreadsheet's
    sheet: str
    cells: tuple  # (cell, old value or None for an append, new text), only cells that change
    guard: str
    meta: str
    book: dict  # the spreadsheet as read for the plan: sheet ids and developer metadata


def _plan(book, sheet, cells, meta):
    raw = json.dumps([sheet, [[cell, old] for cell, old, _ in cells]])
    return Plan(_title(book), sheet, tuple(cells), google.guard(raw), meta, book)


def _update_target(book, input):
    """(sheet, top left, span) of an update; the span covers exactly the values given."""
    name, start, span = _span(input)
    return _sheet(book, name), start, span


def _span(input):
    """(sheet name or None, top left, span) of an update, from its input alone."""
    name, start, end = _parse(input["range"])
    values = input["values"]
    height, width = len(values), max((len(r) for r in values), default=0)
    if not width:
        raise Denied(EMPTY)
    if end and (height > end[1] - start[1] + 1 or width > end[0] - start[0] + 1):
        raise Denied(NO_FIT)
    first, last = _cell(*start), _cell(start[0] + width - 1, start[1] + height - 1)
    return name, start, first if first == last else first + ":" + last


def _update(ctx, client, token, input):
    book = _book(ctx, client, token, input["file_id"])
    sheet, start, span = _update_target(book, input)
    _, rows = _values(ctx, client, token, input["file_id"], _quote(sheet) + "!" + span)
    cells = []
    for i, row in enumerate(input["values"]):
        found = rows[i] if i < len(rows) else []
        for j, new in enumerate(row):
            old = found[j] if j < len(found) else ""
            if not _same(old, new):
                cells.append((_cell(start[0] + j, start[1] + i), old, new))
    return _plan(book, sheet, cells, sheet + " · " + span + " changed")


def _rows(input):
    """The rows to add, trailing blank rows dropped (they write nothing)."""
    rows = [list(r) for r in input["rows"]]
    while rows and not any(rows[-1]):
        rows.pop()
    if not rows:
        raise Denied(EMPTY)
    return rows


def _added(sheet, count):
    return sheet + " · " + str(count) + (" row added" if count == 1 else " rows added")


def _append(ctx, client, token, input):
    book = _book(ctx, client, token, input["file_id"])
    sheet, rows = _sheet(book, input["sheet"]), _rows(input)
    _, data = _values(ctx, client, token, input["file_id"], _quote(sheet))
    top = len(data) + 1  # the first row below everything in the sheet
    cells = [
        (_cell(j, top + i), None, new)
        for i, row in enumerate(rows)
        for j, new in enumerate(row)
        if new != ""
    ]
    return _plan(book, sheet, cells, _added(sheet, len(rows)))


EDITS = {"update": _update, "append": _append}


def _planned(ctx, client, token, input, edit, *, stale):
    """The change as the sheet stands now; with ``stale``, a sheet gone since the card is
    ``Stale`` rather than a refusal."""
    try:
        return EDITS[edit](ctx, client, token, input)
    except Denied as error:
        if stale and str(error) == NO_SHEET:
            raise Stale() from None
        raise


def _metadata(book, name):
    """The value of the spreadsheet's developer metadata ``name``, or None."""
    for item in book.get("developerMetadata") or ():
        if isinstance(item, dict) and item.get("metadataKey") == name:
            return item.get("metadataValue")
    return None


def _wrote(book, key):
    """True when this key's write landed: it carries the key in the same atomic batch."""
    return _metadata(book, WRITE_KEY) == _fill(key)


def _grow(sheet, at):
    """appendDimension requests that make the sheet's grid reach every cell in ``at``: Sheets
    refuses a write past the last row or column, and a sheet sized to its data (an imported CSV)
    ends right below it."""
    grid = sheet.get("gridProperties") or {}
    sheet_id, requests = sheet.get("sheetId", 0), []
    for dimension, name, index in (("ROWS", "rowCount", "rowIndex"),
                                   ("COLUMNS", "columnCount", "columnIndex")):  # fmt: skip
        count, needed = grid.get(name), max((a[index] + 1 for a in at), default=0)
        if isinstance(count, int) and needed > count:
            requests.append({"appendDimension": {"sheetId": sheet_id, "dimension": dimension,
                                                 "length": needed - count}})  # fmt: skip
    return requests


def _write(ctx, client, token, file_id, plan, key):
    """Write exactly the plan's cells, as a person would type them, and record the key, in one
    atomic batch. Each cell is pasted on its own; a cleared cell, or text with a tab or line
    break (which a paste would split), is set directly. The grid grows first when the cells
    reach past it."""
    sheet = next(p for p in _sheets(plan.book) if p["title"] == plan.sheet)
    sheet_id = sheet.get("sheetId", 0)
    places = []
    for cell, _, _ in plan.cells:
        letters, row = re.fullmatch(CELL, cell).groups()
        places.append({"sheetId": sheet_id, "rowIndex": int(row) - 1, "columnIndex": _col(letters)})
    requests = _grow(sheet, places)
    for at, (_, _, new) in zip(places, plan.cells, strict=True):
        if new and not set(new) & set("\t\r\n"):
            requests.append({"pasteData": {"coordinate": at, "data": new, "type": "PASTE_NORMAL",
                                           "delimiter": "\t"}})  # fmt: skip
            continue
        value = {"userEnteredValue": {"stringValue": new}} if new else {}
        requests.append({"updateCells": {"rows": [{"values": [value]}],
                                         "fields": "userEnteredValue", "start": at}})  # fmt: skip
    proof = {"metadataKey": WRITE_KEY, "metadataValue": _fill(key)}
    if _metadata(plan.book, WRITE_KEY) is None:
        proof.update(location={"spreadsheet": True}, visibility="PROJECT")
        requests.append({"createDeveloperMetadata": {"developerMetadata": proof}})
    else:  # one entry per file, reused by every write
        lookup = {"developerMetadataLookup": {"metadataKey": WRITE_KEY}}
        requests.append({"updateDeveloperMetadata": {"dataFilters": [lookup],
                         "developerMetadata": proof, "fields": "metadataValue"}})  # fmt: skip
    with ctx.watching(file_id):
        google.call(client, token, "POST", API + file_id + ":batchUpdate", {"requests": requests})


# ---------------------------------------------------------------- cards


def _card(file_id, title, meta, kind, cells=None):
    return google.card("sheets", file_id, title, _url(file_id), meta, kind, cells=cells)


def _result(file_id, title, key, made):
    return {"file_id": file_id, "url": _url(file_id), "title": title, "key": key, "card": made}


# ---------------------------------------------------------------- tools


list_files = google.listing("sheets")
verify = google.verify


def read_range(ctx, client, token, resource, input, key):
    file_id = input["file_id"]
    ctx.file(file_id, "sheets")
    book = _book(ctx, client, token, file_id)
    found, shown = _values(ctx, client, token, file_id, input["range"], "FORMATTED_VALUE")
    _, formulas = _values(ctx, client, token, file_id, input["range"])
    try:
        _, start, _ = _parse(str(found.get("range", "")))
    except Denied:
        raise Denied("Unsupported Google response.") from None
    result = {"title": _title(book), "sheets": [p["title"] for p in _sheets(book)],
              "range": str(found.get("range", "")), "values": [], "formulas": {}}  # fmt: skip
    left = CAP_CELLS
    for i, row in enumerate(shown):
        if left <= 0:
            result["truncated"] = True
            break
        if len(row) > left:
            result["truncated"] = True
        result["values"].append([_text(v) for v in row[:left]])
        left -= len(row[:left])
        raw = formulas[i] if i < len(formulas) else []
        for j, value in enumerate(raw[: len(result["values"][-1])]):
            if isinstance(value, str) and value.startswith("="):
                result["formulas"][_cell(start[0] + j, start[1] + i)] = value
    return result


def _fill(key):
    """The developer metadata value a fill or write carries: unique to its key."""
    return hashlib.sha256(google.checked_key(key).encode()).hexdigest()[:32]


def _filled(book, key):
    return _metadata(book, FILL_KEY) == _fill(key)


def create(ctx, client, token, resource, input, key):
    title = input["title"].strip() or "Untitled"
    header = list(input["header"])
    while header and not header[-1]:
        header.pop()
    file_id, done = google.made(ctx, client, token, key, title, MIME, "sheets")
    made = _card(file_id, title, META, "new")
    if done:
        return _result(file_id, title, key, made)
    book = _book(ctx, client, token, file_id)
    if not _filled(book, key):  # else it was filled before a crash
        sheets = _sheets(book)
        empty = len(sheets) == 1 and not book.get("developerMetadata")
        if not empty or _values(ctx, client, token, file_id, _quote(sheets[0]["title"]))[1]:
            raise Denied(CHANGED)  # someone worked in it first: write nothing
        cells = [{"userEnteredValue": {"stringValue": h}} for h in header]
        location = {"sheetId": sheets[0].get("sheetId", 0), "rowIndex": 0, "columnIndex": 0}
        requests = [{"updateCells": {"rows": [{"values": cells}], "fields": "userEnteredValue",
                                     "start": location}}] if cells else []  # fmt: skip
        requests.append(
            {"createDeveloperMetadata": {"developerMetadata": {
                "metadataKey": FILL_KEY, "metadataValue": _fill(key),
                "location": {"spreadsheet": True}, "visibility": "PROJECT"}}}
        )  # fmt: skip
        with ctx.watching(file_id):
            google.call(client, token, "POST", API + file_id + ":batchUpdate",
                        {"requests": requests})  # fmt: skip
    with ctx.watching(file_id):
        google.mark(client, token, file_id, key)
    return _result(file_id, title, key, made)


def find_created(ctx, client, token, resource, key, input=None):
    """The sheet this key created, once its fill landed (marking it done), else None."""
    found = google.created(client, token, key)
    if found is None:
        return None
    file_id, title = found["id"], str(found.get("name", ""))
    if (found.get("appProperties") or {}).get(google.EDIT_KEY) != key:
        if not _filled(_book(ctx, client, token, file_id), key):
            return None
        with ctx.watching(file_id):
            google.mark(client, token, file_id, key)
    return _result(file_id, title, key, _card(file_id, title, META, "new"))


def _propose(edit):
    def propose(ctx, client, token, resource, input):
        ctx.file(input["file_id"], "sheets")
        plan = EDITS[edit](ctx, client, token, input)
        if not plan.cells:
            raise Denied(NO_CHANGE)
        if len(plan.cells) > CAP_CELLS:
            raise Denied(TOO_LARGE)
        cells = [{"cell": c, "old": None if old is None else _text(old), "new": new}
                 for c, old, new in plan.cells]  # fmt: skip
        return _card(input["file_id"], plan.title, plan.meta, "proposed", cells), plan.guard

    return propose


def _settled(ctx, client, token, key, input, edit, *, stale, resume=False):
    """(the plan, None) when this key's write still has to be made, else (None, the result)."""
    file_id = input["file_id"]

    def fetch():
        try:
            plan = _planned(ctx, client, token, input, edit, stale=False)
        except Denied as error:
            if str(error) != NO_SHEET:
                raise
            # The sheet was renamed or deleted: a write that landed is still proved by its key.
            return {"plan": None, "book": _book(ctx, client, token, file_id), "revisionId": ""}
        return {"plan": plan, "book": plan.book, "revisionId": plan.guard}

    state = google.settled(ctx, client, token, file_id, key, fetch,
                           lambda found: _wrote(found["book"], key), resume=resume)  # fmt: skip
    if state is not None and state["plan"] is None:
        raise Stale() if stale else Denied(NO_SHEET)
    if state is not None:
        return state["plan"], None
    book = _book(ctx, client, token, file_id)  # the sheet may be renamed or gone since: no lookup
    if edit == "update":
        name, _, span = _span(input)
        titles = [p["title"] for p in _sheets(book)]
        meta = (name or (titles[0] if titles else "")) + " · " + span + " changed"
    else:
        meta = _added(input["sheet"], len(_rows(input)))
    made = _card(file_id, _title(book), meta, "edited")
    return None, _result(file_id, _title(book), key, made)


def _edit(edit):
    def run(ctx, client, token, resource, input, key, guard=None):
        file_id = input["file_id"]
        ctx.file(file_id, "sheets")
        plan, finished = _settled(ctx, client, token, key, input, edit, stale=guard is not None)
        if finished is not None:
            return finished
        if guard is not None and guard != plan.guard:
            raise Stale()
        if not plan.cells:
            raise Denied(NO_CHANGE)

        def write():
            # Sheets cannot make a write conditional: read the cells again right before it.
            fresh = _planned(ctx, client, token, input, edit, stale=True)
            if fresh.guard != plan.guard:
                raise Stale()
            _write(ctx, client, token, file_id, fresh, key)

        google.commit(ctx, client, token, file_id, key, plan.guard, write)
        return _result(file_id, plan.title, key, _card(file_id, plan.title, plan.meta, "edited"))

    return run


def _find(edit):
    def find(ctx, client, token, resource, key, input=None):
        """The finished result when this key's write landed (marking it done), else None."""
        ctx.file((input or {}).get("file_id"), "sheets")
        return _settled(ctx, client, token, key, input, edit, stale=False, resume=True)[1]

    return find


def _tool(name, title, description, properties, run, **options):
    return google.tool("google_sheets", name, title, description, properties, run, **options)


_tool(
    "list_files",
    "List Google Sheets",
    "List the Google Sheets this workspace shared with Aedrova, and the folder for new sheets.",
    {},
    list_files,
    effect="read",
)
_tool(
    "read_range",
    "Read Google Sheets range",
    "Read up to 500 cells of a shared Google Sheet: the values as shown, the formulas behind"
    " them, and the names of its sheets.",
    {"file_id": FILE_ID, "range": RANGE},
    read_range,
    effect="read",
)
_tool(
    "create",
    "Create Google Sheet",
    "Create a Google Sheet in the workspace's folder for Bud files, with a header row.",
    {"title": {"type": "string", "maxLength": 300},
     "header": {"type": "array", "maxItems": 200, "items": {"type": "string", "maxLength": 1000}}},
    create,
    verify=verify,
    find=find_created,
)  # fmt: skip
_tool(
    "append_rows",
    "Add Google Sheets rows",
    "Add rows below the last row of one sheet in a shared Google Sheet.",
    {"file_id": FILE_ID, "sheet": {"type": "string", "maxLength": 200}, "rows": ROWS},
    _edit("append"),
    risk="consequential",
    verify=verify,
    find=_find("append"),
    risk_for=google.risk("sheets"),
    propose=_propose("append"),
)
_tool(
    "update_range",
    "Edit Google Sheets cells",
    "Change cells of a shared Google Sheet. The range's top left cell is where the values"
    " start; only cells whose value changes are written.",
    {"file_id": FILE_ID, "range": RANGE, "values": ROWS},
    _edit("update"),
    risk="consequential",
    verify=verify,
    find=_find("update"),
    risk_for=google.risk("sheets"),
    propose=_propose("update"),
)
