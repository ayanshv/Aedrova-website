"""Google Sheets tools: the file list decides access and risk, approvals show every changed
cell with its old and new value, a stale preview writes nothing, and a retry never writes
twice. All Google calls are mocked."""

import copy
import json
import re
from datetime import date
from types import SimpleNamespace
from urllib.parse import parse_qs, unquote

import httpx
import pytest
from cryptography.fernet import Fernet

from aedrova_site.bud_tools import registry, tools, validate
from aedrova_site.bud_tools.http import Uncertain
from aedrova_site.bud_tools.registry import Stale
from aedrova_site.google_files import NOT_LISTED, OTHER_ACCOUNT, UNAVAILABLE, GoogleFiles
from aedrova_site.store import Denied, Store

WS = "ws-1"
ME = "ana@example.com"
OTHER = "bo@example.com"
TOKEN = "tok"
KEY = "task-1:3"
ROW = {"workspace": WS, "resource": ME, "connected_by": "user-1", "provider": "google"}
MIME = "application/vnd.google-apps.spreadsheet"
TOO_LARGE = "That change is too large to approve at once. Split it into smaller edits."


# ---------------------------------------------------------------- a small fake Google


def col(letters):
    n = 0
    for ch in letters.upper():
        n = n * 26 + ord(ch) - 64
    return n - 1


def letters(n):
    out = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        out = chr(65 + r) + out
    return out


def parse(a1):
    """(sheet or None, (c0, r0), (c1, r1) or None) with 0-based indices."""
    sheet, _, cells = a1.rpartition("!")
    if not _ and re.fullmatch(r"[A-Za-z]+[0-9]+(:[A-Za-z]+[0-9]+)?", a1) is None:
        sheet, cells = a1, ""
    sheet = sheet[1:-1].replace("''", "'") if sheet.startswith("'") else (sheet or None)
    if not cells:
        return sheet, (0, 0), None
    found = [re.fullmatch(r"([A-Za-z]+)([0-9]+)", c).groups() for c in cells.split(":")]
    start = (col(found[0][0]), int(found[0][1]) - 1)
    end = (col(found[-1][0]), int(found[-1][1]) - 1)
    return sheet, start, end


def entered(text):
    """A value as Sheets stores what a person types: formulas, numbers, booleans, dates as day
    serials, and a leading ' forcing text (dropped)."""
    if text.startswith("'"):
        return text[1:]
    if re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        return (date.fromisoformat(text) - date(1899, 12, 30)).days
    if text.startswith("="):
        return {"f": text.upper().replace(" ", ""), "v": 0}
    if re.fullmatch(r"-?[0-9]+", text):
        return int(text)
    if re.fullmatch(r"-?[0-9]*\.[0-9]+", text):
        return float(text)
    if text.upper() in {"TRUE", "FALSE"}:
        return text.upper() == "TRUE"
    return text


class FakeBook:
    """A spreadsheet as sheets of cells {(col, row): value}; formulas as {"f", "v"}."""

    def __init__(self, title, sheets=None, props=None):
        self.title, self.props = title, dict(props or {})
        self.metadata = []
        self.sheets = sheets if sheets is not None else [{"id": 0, "title": "Sheet1", "cells": {}}]

    def sheet(self, title):
        if title is None:
            return self.sheets[0]
        return next((s for s in self.sheets if s["title"] == title), None)

    def json(self, file_id):
        return {
            "spreadsheetId": file_id,
            "properties": {"title": self.title},
            "sheets": [
                {
                    "properties": {
                        "sheetId": s["id"],
                        "title": s["title"],
                        "index": i,
                        "gridProperties": {
                            "rowCount": s.get("rows", 1000),
                            "columnCount": s.get("cols", 26),
                        },
                    }
                }
                for i, s in enumerate(self.sheets)
            ],
            **({"developerMetadata": copy.deepcopy(self.metadata)} if self.metadata else {}),
        }

    def values(self, a1, render):
        name, start, end = parse(a1)
        sheet = self.sheet(name)
        cells = sheet["cells"]
        if end is None:
            end = (sheet.get("cols", 26) - 1, sheet.get("rows", 1000) - 1)
        rows = []
        for r in range(start[1], end[1] + 1):
            row = []
            for c in range(start[0], end[0] + 1):
                value = cells.get((c, r), "")
                if isinstance(value, dict):
                    value = value["f"] if render == "FORMULA" else str(value["v"])
                elif render == "FORMATTED_VALUE":
                    value = (
                        ("TRUE" if value else "FALSE") if isinstance(value, bool) else str(value)
                    )
                row.append(value)
            while row and row[-1] == "":
                row.pop()
            rows.append(row)
        while rows and not rows[-1]:
            rows.pop()
        quoted = "'" + sheet["title"].replace("'", "''") + "'"
        span = letters(start[0]) + str(start[1] + 1) + ":" + letters(end[0]) + str(end[1] + 1)
        result = {"range": quoted + "!" + span, "majorDimension": "ROWS"}
        if rows:
            result["values"] = rows
        return result

    def write(self, a1, value):
        name, start, end = parse(a1)
        assert end in (None, start), "one cell per range"
        sheet = self.sheet(name)
        assert sheet is not None
        if value == "":
            sheet["cells"].pop(start, None)
        else:
            sheet["cells"][start] = entered(value)

    def grid(self, name=None):
        """The sheet's cells as {"B4": value}."""
        return {
            letters(c) + str(r + 1): v for (c, r), v in sorted(self.sheet(name)["cells"].items())
        }


class FakeGoogle:
    def __init__(self):
        self.books, self.seen, self.writes, self.status = {}, [], [], {}
        self.created = 0
        self.drop_done = None  # a key whose done-marker PATCH fails once, as in a crash
        self.lose_answer = False  # the next write is applied but answers 500
        self.on_begin = None  # runs when a pending marker is set (someone edits at that moment)

    def __call__(self, request):
        self.seen.append(request)
        if request.headers.get("authorization") != "Bearer " + TOKEN:
            return httpx.Response(401, json={"error": {"code": 401}})
        url = unquote(str(request.url))
        for pattern, status in self.status.items():
            if pattern in url:
                return httpx.Response(status, json={"error": {"code": status}})
        path, method = request.url.path, request.method
        if request.url.host == "sheets.googleapis.com":
            return self.sheets(request, unquote(request.url.raw_path.decode().split("?")[0]))
        assert request.url.host == "www.googleapis.com"
        if path == "/drive/v3/files" and method == "POST":
            body = json.loads(request.content)
            assert body["mimeType"] == MIME
            self.created += 1
            file_id = "new-" + str(self.created)
            self.books[file_id] = FakeBook(body["name"], props=body.get("appProperties"))
            self.books[file_id].parents = body["parents"]
            return httpx.Response(200, json={"id": file_id, "name": body["name"]})
        if path == "/drive/v3/files" and method == "GET":
            q = parse_qs(request.url.query.decode())["q"][0]
            key, value = re.search(r"key='([^']+)' and value='([^']+)'", q).groups()
            found = [
                {"id": i, "name": b.title, "appProperties": b.props}
                for i, b in self.books.items()
                if b.props.get(key) == value
            ]
            return httpx.Response(200, json={"files": found})
        file_id = path.rsplit("/", 1)[1]
        book = self.books.get(file_id)
        if book is None:
            return httpx.Response(404, json={"error": {"code": 404}})
        if method == "PATCH":
            props = json.loads(request.content)["appProperties"]
            if self.drop_done and props.get("aedrova_edit") == self.drop_done:
                self.drop_done = None
                return httpx.Response(500, json={"error": {"code": 500}})
            for name, value in props.items():
                if value is None:
                    book.props.pop(name, None)
                else:
                    book.props[name] = value
            if str(props.get("aedrova_edit")).startswith("pending:") and self.on_begin:
                self.on_begin(), setattr(self, "on_begin", None)
        return httpx.Response(200, json={"id": file_id, "name": book.title,
                                         "appProperties": book.props})  # fmt: skip

    def sheets(self, request, path):
        pattern = r"/v4/spreadsheets/([^/:]+)(?::batchUpdate|/values(?::batchUpdate|/(.+)))?"
        match = re.fullmatch(pattern, path)
        book = self.books.get(match[1])
        if book is None:
            return httpx.Response(404, json={"error": {"code": 404}})
        query = parse_qs(request.url.query.decode())
        if request.method == "GET" and match[2]:
            render = query.get("valueRenderOption", ["FORMATTED_VALUE"])[0]
            if book.sheet(parse(match[2])[0]) is None:
                return httpx.Response(400, json={"error": {"code": 400}})
            return httpx.Response(200, json=book.values(match[2], render))
        if request.method == "GET":
            return httpx.Response(200, json=book.json(match[1]))
        body = json.loads(request.content)
        saved = (copy.deepcopy(book.sheets), copy.deepcopy(book.metadata))
        try:
            assert not path.endswith("/values:batchUpdate")
            for item in body["requests"]:
                self.apply(book, item)
        except (AssertionError, KeyError, ValueError):
            book.sheets, book.metadata = saved  # a batch is all or nothing
            return httpx.Response(400, json={"error": {"code": 400}})
        self.writes.append((match[1], body))
        if self.lose_answer:
            self.lose_answer = False
            return httpx.Response(500, json={"error": {"code": 500}})
        return httpx.Response(200, json={"spreadsheetId": match[1]})

    @staticmethod
    def inside(sheet, column, row):
        """Sheets refuses a write past the sheet's last row or column."""
        assert column < sheet.get("cols", 26) and row < sheet.get("rows", 1000), "past the grid"

    @staticmethod
    def apply(book, request):
        if "appendDimension" in request:
            r = request["appendDimension"]
            assert r["length"] > 0
            sheet = next(s for s in book.sheets if s["id"] == r["sheetId"])
            size = {"ROWS": ("rows", 1000), "COLUMNS": ("cols", 26)}[r["dimension"]]
            sheet[size[0]] = sheet.get(*size) + r["length"]
        elif "updateCells" in request:
            r = request["updateCells"]
            assert r["fields"] == "userEnteredValue"
            sheet = next(s for s in book.sheets if s["id"] == r["start"]["sheetId"])
            for i, row in enumerate(r["rows"]):
                for j, cell in enumerate(row["values"]):
                    at = (r["start"]["columnIndex"] + j, r["start"]["rowIndex"] + i)
                    FakeGoogle.inside(sheet, *at)
                    if "userEnteredValue" in cell:
                        sheet["cells"][at] = cell["userEnteredValue"]["stringValue"]
                    else:
                        sheet["cells"].pop(at, None)
        elif "pasteData" in request:
            r = request["pasteData"]
            assert r["type"] == "PASTE_NORMAL" and r["delimiter"] == "\t"
            assert r["data"] and not set(r["data"]) & set("\t\r\n")
            at = r["coordinate"]
            sheet = next(s for s in book.sheets if s["id"] == at["sheetId"])
            FakeGoogle.inside(sheet, at["columnIndex"], at["rowIndex"])
            sheet["cells"][(at["columnIndex"], at["rowIndex"])] = entered(r["data"])
        elif "updateDeveloperMetadata" in request:
            r = request["updateDeveloperMetadata"]
            assert r["fields"] == "metadataValue"
            [lookup] = r["dataFilters"]
            name = lookup["developerMetadataLookup"]["metadataKey"]
            found = [m for m in book.metadata if m["metadataKey"] == name]
            assert found
            for m in found:
                m["metadataValue"] = r["developerMetadata"]["metadataValue"]
        elif "createDeveloperMetadata" in request:
            meta = request["createDeveloperMetadata"]["developerMetadata"]
            assert meta["location"] == {"spreadsheet": True}
            assert meta["visibility"] == "PROJECT"
            book.metadata.append({"metadataKey": meta["metadataKey"],
                                  "metadataValue": meta["metadataValue"]})  # fmt: skip
        else:
            raise AssertionError("Unexpected Sheets request " + json.dumps(request))

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def files(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'sheets.db'}", Fernet.generate_key().decode())
    yield GoogleFiles(store)
    store.engine.dispose()


@pytest.fixture
def google():
    return FakeGoogle()


@pytest.fixture
def bound(files):
    connections = SimpleNamespace(google_files=files)

    def get(name):
        tool = next(t for t in tools() if t.name == name)
        return registry._bind(tool, connections, ROW, {}, [ME])

    return get


def budget():
    return FakeBook(
        "Budget",
        [
            {"id": 0, "title": "Q1", "cells": {
                (0, 0): "Item", (1, 0): "Cost",
                (0, 1): "Rent", (1, 1): 1200,
                (0, 2): "Food", (1, 2): 300,
                (0, 3): "Total", (1, 3): {"f": "=SUM(B2:B3)", "v": 1500},
            }},
            {"id": 7, "title": "Notes 'Q1'", "cells": {(0, 0): "Draft"}},
        ],
    )  # fmt: skip


def listed(files, google, file_id="s1", origin="picked", account=ME, app="sheets", book=None):
    google.books[file_id] = book or budget()
    files.add(WS, file_id, app, "Budget", origin, account, "user-1")


def run(tool, google, input, key=KEY, **extra):
    with google.client() as client:
        return tool.run(client, TOKEN, ME, validate(tool, input), key, **extra)


def propose(tool, google, input):
    with google.client() as client:
        return tool.propose(client, TOKEN, ME, input)


def cell_writes(google):
    """The cells each write batch set, as "B4" names."""
    result = []
    for _, body in google.writes:
        starts = [
            (r.get("pasteData") or {}).get("coordinate")
            or (r.get("updateCells") or {}).get("start")
            for r in body["requests"]
        ]
        result.append([letters(a["columnIndex"]) + str(a["rowIndex"] + 1) for a in starts if a])
    return result


UPDATE = {"file_id": "s1", "range": "Q1!B2:B3", "values": [["1250"], ["300"]]}
APPEND = {"file_id": "s1", "sheet": "Q1", "rows": [["Gym", "40"], ["Books", ""]]}


# ---------------------------------------------------------------- registration


def test_sheets_tools_are_registered_with_their_effects_and_risks():
    by_name = {t.name: t for t in tools() if t.provider == "google_sheets"}
    assert {n: (t.effect, t.risk) for n, t in by_name.items()} == {
        "google_sheets.list_files": ("read", "low"),
        "google_sheets.read_range": ("read", "low"),
        "google_sheets.create": ("write", "low"),
        "google_sheets.append_rows": ("write", "consequential"),
        "google_sheets.update_range": ("write", "consequential"),
    }
    for name in ("google_sheets.append_rows", "google_sheets.update_range"):
        assert by_name[name].risk_for is not None and by_name[name].propose is not None
    assert all(t.scopes <= {"https://www.googleapis.com/auth/drive.file"} for t in by_name.values())


# ---------------------------------------------------------------- reads


def test_list_files_shows_only_sheets_with_their_state_and_the_folder(files, google, bound):
    listed(files, google, "s1")
    listed(files, google, "s2", origin="created")
    listed(files, google, "s3", account=OTHER)
    listed(files, google, "d1", app="docs")
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")

    result = run(bound("google_sheets.list_files"), google, {})

    assert result["folder"] == "Bud files"
    assert [(f["file_id"], f["origin"], f["status"]) for f in result["files"]] == [
        ("s1", "picked", "ready"),
        ("s2", "created", "ready"),
        ("s3", "picked", OTHER_ACCOUNT),
    ]
    assert google.seen == []


def test_read_range_returns_values_formulas_and_sheet_names(files, google, bound):
    listed(files, google)
    result = run(bound("google_sheets.read_range"), google, {"file_id": "s1", "range": "Q1!A1:B4"})
    assert result == {
        "title": "Budget",
        "sheets": ["Q1", "Notes 'Q1'"],
        "range": "'Q1'!A1:B4",
        "values": [["Item", "Cost"], ["Rent", "1200"], ["Food", "300"], ["Total", "1500"]],
        "formulas": {"B4": "=SUM(B2:B3)"},
    }


def test_read_range_caps_at_500_cells(files, google, bound):
    book = budget()
    book.sheets[0]["cells"] = {(c, r): "x" for c in range(10) for r in range(80)}
    listed(files, google, book=book)
    result = run(bound("google_sheets.read_range"), google, {"file_id": "s1", "range": "Q1!A1:J80"})
    assert sum(len(row) for row in result["values"]) == 500
    assert result["truncated"] is True


def test_unlisted_and_other_account_files_are_refused_before_google(files, google, bound):
    google.books["s9"] = budget()
    listed(files, google, "s3", account=OTHER)
    read = bound("google_sheets.read_range")
    with pytest.raises(Denied, match="^" + re.escape(NOT_LISTED) + "$"):
        run(read, google, {"file_id": "s9", "range": "A1:B2"})
    with pytest.raises(Denied, match="^" + re.escape(OTHER_ACCOUNT) + "$"):
        run(read, google, {"file_id": "s3", "range": "A1:B2"})
    with pytest.raises(Denied, match="^" + re.escape(NOT_LISTED) + "$"):
        bound("google_sheets.update_range").risk_for(WS, {**UPDATE, "file_id": "s9"})
    with pytest.raises(Denied, match="^" + re.escape(NOT_LISTED) + "$"):
        propose(bound("google_sheets.append_rows"), google, {**APPEND, "file_id": "s9"})
    with google.client() as client:
        with pytest.raises(Denied, match="^" + re.escape(NOT_LISTED) + "$"):
            bound("google_sheets.update_range").find(
                client, TOKEN, ME, KEY, {**UPDATE, "file_id": "s9"}
            )
    assert google.seen == []


def test_a_doc_id_is_not_read_as_a_sheet(files, google, bound):
    listed(files, google, "d1", app="docs")
    with pytest.raises(Denied, match="not a Google Sheet"):
        run(bound("google_sheets.read_range"), google, {"file_id": "d1", "range": "A1"})


def test_google_404_marks_the_file_unavailable(files, google, bound):
    files.add(WS, "s1", "sheets", "Budget", "picked", ME, "user-1")  # deleted in Google
    with pytest.raises(Denied, match="^" + re.escape(UNAVAILABLE) + "$"):
        run(bound("google_sheets.read_range"), google, {"file_id": "s1", "range": "A1"})
    assert files.get(WS, "s1")["available"] == 0


# ---------------------------------------------------------------- create


NEW = {"title": "Costs", "header": ["Item", "Cost", "=Owner"]}


def test_create_needs_a_bud_folder(files, google, bound):
    with pytest.raises(Denied, match=r"^Pick a folder for Bud files first\.$"):
        run(bound("google_sheets.create"), google, NEW)
    assert google.seen == []


def test_create_makes_the_sheet_in_the_folder_with_its_header(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_sheets.create")

    result = run(create, google, NEW)

    book = google.books["new-1"]
    assert book.parents == ["folder-1"] and book.props["aedrova_create"] == KEY
    assert book.grid() == {"A1": "Item", "B1": "Cost", "C1": "=Owner"}  # header is text
    assert len(google.writes) == 1 and len(book.metadata) == 1
    row = files.get(WS, "new-1")
    assert (row["origin"], row["app"], row["title"]) == ("created", "sheets", "Costs")
    assert result["file_id"] == "new-1" and result["key"] == KEY
    assert result["card"] == {
        "app": "sheets",
        "file_id": "new-1",
        "title": "Costs",
        "url": "https://docs.google.com/spreadsheets/d/new-1/edit",
        "meta": "Google Sheets",
        "kind": "new",
    }
    with google.client() as client:
        assert create.verify(client, TOKEN, ME, result) is True


def test_create_retry_after_a_crash_does_not_make_a_second_sheet(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_sheets.create")
    first = run(create, google, NEW)

    with google.client() as client:
        assert create.find(client, TOKEN, ME, KEY, NEW)["file_id"] == first["file_id"]
        assert create.find(client, TOKEN, ME, "task-9:1", NEW) is None
    again = run(create, google, NEW)

    assert again["file_id"] == first["file_id"] and google.created == 1
    assert len(google.writes) == 1


def test_create_finishes_a_sheet_made_before_a_crash(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    google.books["new-0"] = FakeBook("Costs", props={"aedrova_create": KEY})
    create = bound("google_sheets.create")
    with google.client() as client:
        assert create.find(client, TOKEN, ME, KEY, NEW) is None

    result = run(create, google, NEW)

    assert result["file_id"] == "new-0" and google.created == 0
    assert google.books["new-0"].grid() == {"A1": "Item", "B1": "Cost", "C1": "=Owner"}


@pytest.mark.parametrize("touch", ["cell", "sheet"])
def test_create_never_fills_a_sheet_someone_changed(files, google, bound, touch):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    book = FakeBook("Costs", props={"aedrova_create": KEY})  # made, then the worker stopped
    if touch == "cell":
        book.sheets[0]["cells"][(3, 5)] = "Mine"
    else:
        book.sheets.append({"id": 3, "title": "Mine", "cells": {}})
    google.books["new-0"] = book
    create = bound("google_sheets.create")

    with pytest.raises(Denied, match="Bud left it as it is"):
        run(create, google, NEW)
    with google.client() as client:
        assert create.find(client, TOKEN, ME, KEY, NEW) is None
        assert create.verify(client, TOKEN, ME, {"file_id": "new-0", "key": KEY}) is False
    assert google.writes == [] and "aedrova_edit" not in book.props


def test_create_header_that_matches_is_not_proof_of_the_fill(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    book = FakeBook("Costs", props={"aedrova_create": KEY})
    book.sheets[0]["cells"] = {(0, 0): "Item", (1, 0): "Cost", (2, 0): "=Owner"}  # a person
    google.books["new-0"] = book
    create = bound("google_sheets.create")
    with google.client() as client:
        assert create.find(client, TOKEN, ME, KEY, NEW) is None
    with pytest.raises(Denied, match="Bud left it as it is"):
        run(create, google, NEW)


def crash_after_write(google, tool, input):
    """Run once with the done-marker PATCH failing, as if the worker died after the write."""
    google.drop_done = KEY
    with pytest.raises(Denied):
        run(tool, google, input)
    assert google.drop_done is None


def test_create_retry_after_a_lost_marker_fills_once(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_sheets.create")
    crash_after_write(google, create, NEW)
    with google.client() as client:
        found = create.find(client, TOKEN, ME, KEY, NEW)
        assert found["file_id"] == "new-1" and found["card"]["kind"] == "new"

    again = run(create, google, NEW)

    assert again["file_id"] == "new-1" and google.created == 1 and len(google.writes) == 1
    assert google.books["new-1"].props["aedrova_edit"] == KEY


def test_create_without_a_header_still_finds_its_sheet(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_sheets.create")
    crash_after_write(google, create, {"title": "Blank", "header": []})
    with google.client() as client:
        assert create.find(client, TOKEN, ME, KEY, {"title": "Blank", "header": []}) is not None
    assert google.books["new-1"].grid() == {}


# ---------------------------------------------------------------- risk and proposals


def test_edits_to_picked_files_are_consequential_and_created_files_low(files, google, bound):
    listed(files, google, "s1", origin="picked")
    listed(files, google, "s2", origin="created")
    for name in ("google_sheets.update_range", "google_sheets.append_rows"):
        tool = bound(name)
        assert tool.risk_for(WS, {**UPDATE, "file_id": "s1"}) == "consequential"
        assert tool.risk_for(WS, {**UPDATE, "file_id": "s2"}) == "low"


def test_propose_update_shows_only_changed_cells_with_old_and_new(files, google, bound):
    listed(files, google)
    values = [["Rent", "1250"], ["Food", "300"], ["Total", "=SUM(B2:B3)*2"]]
    input = {"file_id": "s1", "range": "Q1!A2:B4", "values": values}
    made, guard = propose(bound("google_sheets.update_range"), google, input)

    assert made == {
        "app": "sheets",
        "file_id": "s1",
        "title": "Budget",
        "url": "https://docs.google.com/spreadsheets/d/s1/edit",
        "meta": "Q1 · A2:B4 changed",
        "kind": "proposed",
        "cells": [
            {"cell": "B2", "old": "1200", "new": "1250"},
            {"cell": "B4", "old": "=SUM(B2:B3)", "new": "=SUM(B2:B3)*2"},
        ],
    }
    assert "Item" not in json.dumps(made) and "Draft" not in json.dumps(made)
    assert re.fullmatch(r"[0-9a-f]{64}", guard)
    assert google.writes == []


def test_propose_update_on_the_first_sheet_and_an_empty_cell(files, google, bound):
    listed(files, google)
    made, _ = propose(bound("google_sheets.update_range"), google,
                      {"file_id": "s1", "range": "C1", "values": [["Note"]]})  # fmt: skip
    assert made["meta"] == "Q1 · C1 changed"
    assert made["cells"] == [{"cell": "C1", "old": "", "new": "Note"}]


def test_propose_update_with_a_quoted_sheet_name(files, google, bound):
    listed(files, google)
    input = {"file_id": "s1", "range": "'Notes ''Q1'''!A1", "values": [["Final"]]}
    made, _ = propose(bound("google_sheets.update_range"), google, input)
    assert made["meta"] == "Notes 'Q1' · A1 changed"
    assert made["cells"] == [{"cell": "A1", "old": "Draft", "new": "Final"}]


def test_a_change_that_changes_nothing_is_refused(files, google, bound):
    listed(files, google)
    with pytest.raises(Denied, match="already hold"):
        propose(bound("google_sheets.update_range"), google,
                {"file_id": "s1", "range": "Q1!A2:B2", "values": [["Rent", "1200"]]})  # fmt: skip
    with pytest.raises(Denied, match="Add some values"):
        propose(bound("google_sheets.append_rows"), google,
                {"file_id": "s1", "sheet": "Q1", "rows": [["", ""]]})  # fmt: skip


@pytest.mark.parametrize("bad,message", [
    ({"range": "Q9!A1"}, "sheet isn't in the spreadsheet"),
    ({"range": "nonsense range"}, "Give a range like"),
    ({"range": "Q1!A1:A2", "values": [["a", "b"]]}, "fit the range"),
])  # fmt: skip
def test_bad_ranges_are_refused(files, google, bound, bad, message):
    listed(files, google)
    with pytest.raises(Denied, match=message):
        propose(bound("google_sheets.update_range"), google, {**UPDATE, **bad})


def test_propose_append_shows_new_cells_only(files, google, bound):
    listed(files, google)
    made, guard = propose(bound("google_sheets.append_rows"), google, APPEND)
    assert made["meta"] == "Q1 · 2 rows added" and made["kind"] == "proposed"
    assert made["cells"] == [
        {"cell": "A5", "old": None, "new": "Gym"},
        {"cell": "B5", "old": None, "new": "40"},
        {"cell": "A6", "old": None, "new": "Books"},
    ]
    assert re.fullmatch(r"[0-9a-f]{64}", guard)


def test_a_change_over_500_cells_is_refused(files, google, bound):
    listed(files, google)
    with pytest.raises(Denied, match="^" + re.escape(TOO_LARGE) + "$"):
        propose(bound("google_sheets.update_range"), google,
                {"file_id": "s1", "range": "Q1!A10", "values": [["v"] * 167] * 3})  # fmt: skip
    with pytest.raises(Denied, match="^" + re.escape(TOO_LARGE) + "$"):
        propose(bound("google_sheets.append_rows"), google,
                {"file_id": "s1", "sheet": "Q1", "rows": [["v"] * 100] * 6})  # fmt: skip
    input = {"file_id": "s1", "range": "Q1!A10", "values": [["v"] * 100] * 5}
    made, _ = propose(bound("google_sheets.update_range"), google, input)
    assert len(made["cells"]) == 500


# ---------------------------------------------------------------- edits


def test_update_with_its_guard_writes_only_the_card_cells_marks_and_verifies(files, google, bound):
    listed(files, google)
    tool = bound("google_sheets.update_range")
    made, guard = propose(tool, google, UPDATE)

    result = run(tool, google, UPDATE, guard=guard)

    assert cell_writes(google) == [["B2"]] == [[c["cell"] for c in made["cells"]]]
    [(_, body)] = google.writes
    assert body["requests"][0]["pasteData"]["data"] == "1250"
    book = google.books["s1"]
    assert book.grid("Q1")["B2"] == 1250 and book.grid("Q1")["B3"] == 300
    assert book.props["aedrova_edit"] == KEY
    assert result["card"] == {
        "app": "sheets",
        "file_id": "s1",
        "title": "Budget",
        "url": "https://docs.google.com/spreadsheets/d/s1/edit",
        "meta": "Q1 · B2:B3 changed",
        "kind": "edited",
    }
    with google.client() as client:
        assert tool.verify(client, TOKEN, ME, result) is True
        assert tool.find(client, TOKEN, ME, KEY, UPDATE)["file_id"] == "s1"


def test_update_can_clear_a_cell(files, google, bound):
    listed(files, google, origin="created")
    run(bound("google_sheets.update_range"), google,
        {"file_id": "s1", "range": "Q1!B3", "values": [[""]]})  # fmt: skip
    assert "B3" not in google.books["s1"].grid("Q1")


def test_append_writes_after_the_last_row(files, google, bound):
    listed(files, google, origin="created")
    result = run(bound("google_sheets.append_rows"), google, APPEND)
    grid = google.books["s1"].grid("Q1")
    assert (grid["A5"], grid["B5"], grid["A6"]) == ("Gym", 40, "Books") and "B6" not in grid
    assert result["card"]["meta"] == "Q1 · 2 rows added" and "cells" not in result["card"]


def test_append_grows_a_sheet_that_ends_at_its_last_row(files, google, bound):
    book = budget()
    book.sheets[0].update(rows=4, cols=2)  # sized to its data, as an imported CSV is
    listed(files, google, origin="created", book=book)
    run(bound("google_sheets.append_rows"), google, APPEND)
    grid = google.books["s1"].grid("Q1")
    assert (grid["A5"], grid["B5"], grid["A6"]) == ("Gym", 40, "Books")
    [(_, body)] = google.writes
    assert body["requests"][0] == {"appendDimension": {"sheetId": 0, "dimension": "ROWS",
                                                       "length": 2}}  # fmt: skip


def test_append_wider_than_the_sheet_adds_columns(files, google, bound):
    book = budget()
    book.sheets[0].update(rows=10, cols=2)
    listed(files, google, origin="created", book=book)
    run(bound("google_sheets.append_rows"), google,
        {"file_id": "s1", "sheet": "Q1", "rows": [["Gym", "40", "monthly", "yes"]]})  # fmt: skip
    grid = google.books["s1"].grid("Q1")
    assert (grid["C5"], grid["D5"]) == ("monthly", "yes")
    [(_, body)] = google.writes
    assert body["requests"][0] == {"appendDimension": {"sheetId": 0, "dimension": "COLUMNS",
                                                       "length": 2}}  # fmt: skip


def test_a_write_inside_the_grid_adds_no_rows_or_columns(files, google, bound):
    listed(files, google, origin="created")
    run(bound("google_sheets.append_rows"), google, APPEND)
    [(_, body)] = google.writes
    assert not any("appendDimension" in r for r in body["requests"])


def test_one_row_added_says_one_row(files, google, bound):
    listed(files, google)
    made, _ = propose(bound("google_sheets.append_rows"), google,
                      {**APPEND, "rows": [["Gym", "40"]]})  # fmt: skip
    assert made["meta"] == "Q1 · 1 row added"


def test_a_target_cell_changed_after_the_preview_makes_the_write_stale(files, google, bound):
    listed(files, google)
    tool = bound("google_sheets.update_range")
    _, guard = propose(tool, google, UPDATE)
    google.books["s1"].sheets[0]["cells"][(0, 0)] = "Line"  # outside the change: still fine
    run(tool, google, UPDATE, guard=guard, key="task-1:4")
    assert len(google.writes) == 1

    input = {**UPDATE, "values": [["1300"], ["310"]]}
    _, guard = propose(tool, google, input)
    google.books["s1"].sheets[0]["cells"][(1, 2)] = 305  # someone edited B3 after the preview
    with pytest.raises(Stale):
        run(tool, google, input, guard=guard, key="task-1:5")
    assert len(google.writes) == 1


def test_a_formula_changed_after_the_preview_makes_the_write_stale(files, google, bound):
    listed(files, google)
    tool = bound("google_sheets.update_range")
    input = {"file_id": "s1", "range": "Q1!B4", "values": [["=SUM(B2:B3)*2"]]}
    _, guard = propose(tool, google, input)
    google.books["s1"].sheets[0]["cells"][(1, 3)] = {"f": "=SUM(B1:B3)", "v": 1500}
    with pytest.raises(Stale):
        run(tool, google, input, guard=guard)
    assert google.writes == []


def test_a_cell_changed_just_before_the_write_stops_it_and_clears_the_marker(files, google,
                                                                             bound):  # fmt: skip
    listed(files, google)
    tool = bound("google_sheets.update_range")
    _, guard = propose(tool, google, UPDATE)

    def edit():
        google.books["s1"].sheets[0]["cells"][(1, 1)] = 999

    google.on_begin = edit
    with pytest.raises(Stale):
        run(tool, google, UPDATE, guard=guard)
    assert google.writes == [] and "aedrova_edit" not in google.books["s1"].props


def test_a_row_added_after_the_append_preview_makes_the_write_stale(files, google, bound):
    listed(files, google)
    tool = bound("google_sheets.append_rows")
    _, guard = propose(tool, google, APPEND)
    google.books["s1"].sheets[0]["cells"][(0, 4)] = "Tax"  # the rows would now land lower
    with pytest.raises(Stale):
        run(tool, google, APPEND, guard=guard)
    assert google.writes == []


def test_a_deleted_sheet_after_the_preview_is_stale(files, google, bound):
    listed(files, google)
    tool = bound("google_sheets.append_rows")
    _, guard = propose(tool, google, APPEND)
    del google.books["s1"].sheets[0]
    with pytest.raises(Stale):
        run(tool, google, APPEND, guard=guard)
    assert google.writes == []


def test_retry_after_a_finished_write_does_not_write_twice(files, google, bound):
    listed(files, google, origin="created")
    tool = bound("google_sheets.append_rows")
    run(tool, google, APPEND)
    again = run(tool, google, APPEND)
    assert len(google.writes) == 1 and again["file_id"] == "s1"
    assert "A7" not in google.books["s1"].grid("Q1")


# ---------------------------------------------------------------- crash, refusal, unclear outcome


# Sheets parses what is typed: a date becomes a day number and a leading ' is dropped, so the
# cells never read back as the text sent. Only the key's metadata proves such a write landed.
TYPED = {"file_id": "s1", "sheet": "Q1", "rows": [["Gym", "2026-12-14", "'00123"]]}
TYPED_UPDATE = {"file_id": "s1", "range": "Q1!B2:C2", "values": [["2026-12-14", "'0042"]]}
EDITS = [
    ("google_sheets.append_rows", APPEND),
    ("google_sheets.update_range", UPDATE),
    ("google_sheets.append_rows", TYPED),
    ("google_sheets.update_range", TYPED_UPDATE),
]


@pytest.mark.parametrize("name,input", EDITS)
def test_retry_after_a_lost_marker_writes_once(files, google, bound, name, input):
    listed(files, google, origin="created")
    tool = bound(name)
    crash_after_write(google, tool, input)
    with google.client() as client:
        assert tool.find(client, TOKEN, ME, KEY, input)["file_id"] == "s1"

    run(tool, google, input)

    assert len(google.writes) == 1
    assert google.books["s1"].props["aedrova_edit"] == KEY


@pytest.mark.parametrize("name,input", EDITS)
def test_a_write_that_never_landed_is_made_on_retry(files, google, bound, name, input):
    listed(files, google, origin="created")
    tool = bound(name)
    google.status["s1:batchUpdate"] = 500
    with pytest.raises(Uncertain):
        run(tool, google, input)
    assert google.books["s1"].props["aedrova_edit"].startswith("pending:")
    del google.status["s1:batchUpdate"]

    run(tool, google, input)

    assert len(google.writes) == 1 and google.books["s1"].props["aedrova_edit"] == KEY


def human_edit(google, name):
    """Someone changes what the Bud's write would touch: a target cell, or a new last row."""
    cells = google.books["s1"].sheets[0]["cells"]
    if name.endswith("append_rows"):
        cells[(0, 4)] = "Tax"
    else:
        cells[(1, 1)] = 1999


@pytest.mark.parametrize("name,input", EDITS)
def test_a_refused_write_then_a_human_edit_is_never_reported_done(files, google, bound, name,
                                                                  input):  # fmt: skip
    listed(files, google, origin="created")
    tool = bound(name)
    google.status["s1:batchUpdate"] = 400
    with pytest.raises(Denied) as refused:
        run(tool, google, input)
    assert not isinstance(refused.value, Uncertain)
    del google.status["s1:batchUpdate"]
    assert "aedrova_edit" not in google.books["s1"].props
    human_edit(google, name)

    with google.client() as client:
        with pytest.raises(Uncertain):  # resuming cannot prove it was not made
            tool.find(client, TOKEN, ME, KEY, input)
        assert tool.verify(client, TOKEN, ME, {"file_id": "s1", "key": KEY}) is False
    assert google.writes == []


@pytest.mark.parametrize("name,input", EDITS)
def test_an_unclear_write_with_our_change_absent_is_not_counted(files, google, bound, name,
                                                                 input):  # fmt: skip
    listed(files, google, origin="created")
    tool = bound(name)
    google.status["s1:batchUpdate"] = 500
    with pytest.raises(Uncertain):
        run(tool, google, input)
    del google.status["s1:batchUpdate"]
    human_edit(google, name)  # the target moved, but not because of us

    with google.client() as client:
        with pytest.raises(Uncertain):  # resuming cannot prove it was not made
            tool.find(client, TOKEN, ME, KEY, input)
        assert tool.verify(client, TOKEN, ME, {"file_id": "s1", "key": KEY}) is False
    assert google.writes == []


@pytest.mark.parametrize("name,input", EDITS)
def test_an_unclear_write_with_our_change_present_is_landed(files, google, bound, name, input):
    listed(files, google, origin="created")
    tool = bound(name)
    google.lose_answer = True
    with pytest.raises(Uncertain):
        run(tool, google, input)
    google.books["s1"].sheets[0]["cells"][(0, 0)] = "Line"  # an edit elsewhere

    with google.client() as client:
        assert tool.find(client, TOKEN, ME, KEY, input)["file_id"] == "s1"
        assert tool.verify(client, TOKEN, ME, {"file_id": "s1", "key": KEY}) is True
    run(tool, google, input)

    assert len(google.writes) == 1


def test_an_unclear_append_of_typed_values_on_a_created_file_writes_once(files, google, bound):
    listed(files, google, origin="created")
    tool = bound("google_sheets.append_rows")
    google.lose_answer = True
    with pytest.raises(Uncertain):
        run(tool, google, TYPED)
    grid = google.books["s1"].grid("Q1")
    assert (grid["A5"], grid["B5"], grid["C5"]) == ("Gym", 46370, "00123")

    run(tool, google, TYPED)

    assert len(google.writes) == 1 and "A6" not in google.books["s1"].grid("Q1")
    assert google.books["s1"].props["aedrova_edit"] == KEY


def test_every_write_reuses_one_metadata_entry(files, google, bound):
    listed(files, google, origin="created")
    tool = bound("google_sheets.update_range")
    run(tool, google, UPDATE, key="task-1:4")
    run(tool, google, {**UPDATE, "values": [["1300"], ["300"]]}, key="task-1:5")
    [entry] = [m for m in google.books["s1"].metadata if m["metadataKey"] == "aedrova_write"]
    second = [r for r in google.writes[1][1]["requests"] if "pasteData" not in r]
    assert [next(iter(r)) for r in second] == ["updateDeveloperMetadata"]
    with google.client() as client:
        assert tool.find(client, TOKEN, ME, "task-1:5", UPDATE)["file_id"] == "s1"


def test_a_change_inside_a_formula_string_is_a_change(files, google, bound):
    book = budget()
    book.sheets[0]["cells"][(2, 0)] = {"f": '="Total"', "v": "Total"}
    listed(files, google, origin="created", book=book)
    tool = bound("google_sheets.update_range")
    input = {"file_id": "s1", "range": "Q1!C1", "values": [['= "TOTAL"']]}
    made, _ = propose(tool, google, input)
    assert made["cells"] == [{"cell": "C1", "old": '="Total"', "new": '= "TOTAL"'}]
    with pytest.raises(Denied, match="already hold"):
        propose(tool, google, {**input, "values": [['= "Total"']]})  # spaces outside quotes
    run(tool, google, input)
    assert len(google.writes) == 1


@pytest.mark.parametrize("name,input,meta", [
    ("google_sheets.update_range", UPDATE, "Q1 · B2:B3 changed"),
    ("google_sheets.append_rows", APPEND, "Q1 · 2 rows added"),
])  # fmt: skip
def test_a_finished_write_is_reported_done_after_its_sheet_is_renamed(files, google, bound, name,
                                                                      input, meta):  # fmt: skip
    listed(files, google, origin="created")
    tool = bound(name)
    crash_after_write(google, tool, input)
    google.books["s1"].sheets[0]["title"] = "Q1 old"

    with google.client() as client:
        found = tool.find(client, TOKEN, ME, KEY, input)
    assert found["card"]["meta"] == meta and found["card"]["kind"] == "edited"
    assert run(tool, google, input)["card"]["meta"] == meta
    assert len(google.writes) == 1


RESUMED = EDITS


def unclear_write(google, tool, input):
    """A write whose answer never came, and that Google did not make: the pending marker
    stays on the unchanged file."""
    google.status["s1:batchUpdate"] = 500
    with pytest.raises(Uncertain):
        run(tool, google, input)
    del google.status["s1:batchUpdate"]
    assert google.books["s1"].props["aedrova_edit"].startswith("pending:")


@pytest.mark.parametrize("name,input", RESUMED)
def test_resume_with_this_keys_pending_marker_on_an_unchanged_file_is_not_made(
    files, google, bound, name, input
):
    listed(files, google, origin="created")
    tool = bound(name)
    unclear_write(google, tool, input)

    with google.client() as client:
        assert tool.find(client, TOKEN, ME, KEY, input) is None


@pytest.mark.parametrize("name,input", RESUMED)
def test_resume_after_another_key_replaced_the_marker_is_unproved(
    files, google, bound, name, input
):
    listed(files, google, origin="created")
    tool = bound(name)
    unclear_write(google, tool, input)
    google.books["s1"].props["aedrova_edit"] = "task-9:1"  # another write since

    with google.client() as client, pytest.raises(Uncertain):
        tool.find(client, TOKEN, ME, KEY, input)
    assert google.writes == []


@pytest.mark.parametrize("name,input", RESUMED)
def test_resume_when_marking_a_landed_write_is_unclear_is_unproved(
    files, google, bound, name, input
):
    listed(files, google, origin="created")
    tool = bound(name)
    google.lose_answer = True
    with pytest.raises(Uncertain):
        run(tool, google, input)
    google.drop_done = KEY  # the done-marker PATCH answers 500

    with google.client() as client, pytest.raises(Uncertain):
        tool.find(client, TOKEN, ME, KEY, input)
    assert len(google.writes) == 1
