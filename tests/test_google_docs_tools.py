"""Google Docs tools: the file list decides access and risk, approvals show the whole change,
a stale preview writes nothing, and a retry never writes twice. All Google calls are mocked."""

import hashlib
import json
import re
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.fernet import Fernet

from aedrova_site.bud_tools import registry, tools, validate
from aedrova_site.bud_tools.google import CAP_CELLS, CAP_TEXT, call, card, mark, marked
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
DOCS = "https://docs.googleapis.com/v1/documents/"
DRIVE = "https://www.googleapis.com/drive/v3/files"


# ---------------------------------------------------------------- a small fake Google


IMAGE = "\ue000"  # one index unit, as an inline image is in Docs


def utf16(text):
    """Text as UTF-16 code units, the unit of Docs indices: an emoji is two."""
    data = text.encode("utf-16-le")
    return [chr(int.from_bytes(data[i : i + 2], "little")) for i in range(0, len(data), 2)]


def joined(units):
    return "".join(units).encode("utf-16-le", "surrogatepass").decode("utf-16-le")


class FakeDoc:
    """A document as UTF-16 code units; each newline carries its paragraph's style, as in
    Docs. A unit list is kept as the same object while its character stays, so a test can see
    which characters (and their links, styles and comments) a write left alone."""

    def __init__(self, title, paragraphs=(), props=None):
        self.title, self.revision, self.props = title, 1, dict(props or {})
        self.units = []
        for style, text, bullet in paragraphs:
            self.units += [
                [c, "img-" + str(i) if c == IMAGE else None] for i, c in enumerate(utf16(text))
            ]
            self.units.append(["\n", {"named": style, "bullet": bullet}])
        if not self.units:
            self.units.append(["\n", {"named": "NORMAL_TEXT", "bullet": False}])

    def paragraphs(self):
        result, start, text = [], 1, ""
        for i, (char, style) in enumerate(self.units):
            if char == "\n":
                result.append((start, i + 2, text, style))
                start, text = i + 2, ""
            else:
                text += char
        return [(start, end, joined(text), style) for start, end, text, style in result]

    def lines(self):
        return [(s["named"], t, s["bullet"]) for _, _, t, s in self.paragraphs()]

    def _elements(self, start, end):
        """Text runs, and an inline image for each IMAGE unit (its id rides in the unit)."""
        result, run, at = [], "", start
        for offset, (char, extra) in enumerate(self.units[start - 1 : end - 1]):
            if char == IMAGE:
                if run:
                    result.append({"startIndex": at, "textRun": {"content": joined(run)}})
                index = start + offset
                result.append(
                    {"startIndex": index, "inlineObjectElement": {"inlineObjectId": extra}}
                )
                run, at = "", index + 1
            else:
                run += char
        result.append({"startIndex": at, "textRun": {"content": joined(run)}})
        return result

    def json(self, file_id):
        content = [{"endIndex": 1, "sectionBreak": {}}]
        for start, end, _, style in self.paragraphs():
            if style["named"] == "TABLE":  # a one-cell table, for what a section may hold
                cell = {"content": [{"paragraph": {"elements": self._elements(start, end)}}]}
                table = {"tableRows": [{"tableCells": [cell]}]}
                content.append({"startIndex": start, "endIndex": end, "table": table})
                continue
            paragraph = {
                "elements": self._elements(start, end),
                "paragraphStyle": {"namedStyleType": style["named"]},
            }
            if style["bullet"]:
                paragraph["bullet"] = {"listId": "l1"}
            content.append({"startIndex": start, "endIndex": end, "paragraph": paragraph})
        return {
            "documentId": file_id,
            "title": self.title,
            "revisionId": "rev-" + str(self.revision),
            "body": {"content": content},
        }

    def _tables(self):
        return [(s, e) for s, e, _, style in self.paragraphs() if style["named"] == "TABLE"]

    def _styles(self, start, end, change):
        for s, e, _, style in self.paragraphs():
            if s < end and e > start:
                change(style)

    def apply(self, request):
        if "insertText" in request:
            at = request["insertText"]["location"]["index"]
            text = request["insertText"]["text"]
            assert 1 <= at <= len(self.units)
            for start, end in self._tables():  # nor at a table's start or inside it
                assert not start <= at < end, "text can't go into a table"
            template = next(st for c, st in self.units[at - 1 :] if c == "\n")
            new = [[c, dict(template) if c == "\n" else None] for c in utf16(text)]
            self.units[at - 1 : at - 1] = new
        elif "deleteContentRange" in request:
            r = request["deleteContentRange"]["range"]
            assert 1 <= r["startIndex"] < r["endIndex"] < len(self.units) + 1  # never the last
            a, b = r["startIndex"], r["endIndex"]
            tables = self._tables()
            whole = any(a <= start and end == b for start, end in tables)  # a table it deletes
            for start, end in tables:  # nor the newline before a table it keeps,
                assert whole or not a < start == b  # nor part of a table
                assert b <= start or a >= end or (a <= start and end <= b), "cuts a table"
            del self.units[r["startIndex"] - 1 : r["endIndex"] - 1]
        elif "updateParagraphStyle" in request:
            r = request["updateParagraphStyle"]["range"]
            named = request["updateParagraphStyle"]["paragraphStyle"]["namedStyleType"]
            self._styles(r["startIndex"], r["endIndex"], lambda st: st.update(named=named))
        elif "createParagraphBullets" in request:
            r = request["createParagraphBullets"]["range"]
            self._styles(r["startIndex"], r["endIndex"], lambda st: st.update(bullet=True))
        elif "deleteParagraphBullets" in request:
            r = request["deleteParagraphBullets"]["range"]
            self._styles(r["startIndex"], r["endIndex"], lambda st: st.update(bullet=False))
        elif "updateTextStyle" not in request:
            raise AssertionError("Unexpected Docs request " + json.dumps(request))


class FakeGoogle:
    def __init__(self):
        self.docs, self.seen, self.writes, self.status = {}, [], [], {}
        self.created = 0
        self.drop_done = None  # a key whose done-marker PATCH fails once, as in a crash
        self.lose_answer = False  # the next batchUpdate is applied but answers 500

    def __call__(self, request):
        self.seen.append(request)
        if request.headers.get("authorization") != "Bearer " + TOKEN:
            return httpx.Response(401, json={"error": {"code": 401}})
        url = str(request.url)
        for pattern, status in self.status.items():
            if pattern in url:
                return httpx.Response(status, json={"error": {"code": status}})
        path, method = request.url.path, request.method
        if request.url.host == "docs.googleapis.com":
            match = re.fullmatch(r"/v1/documents/([^/:]+)(:batchUpdate)?", path)
            doc = self.docs.get(match[1])
            if doc is None:
                return httpx.Response(404, json={"error": {"code": 404}})
            if method == "GET":
                return httpx.Response(200, json=doc.json(match[1]))
            body = json.loads(request.content)
            required = (body.get("writeControl") or {}).get("requiredRevisionId")
            if required and required != "rev-" + str(doc.revision):
                return httpx.Response(400, json={"error": {"code": 400}})
            self.writes.append((match[1], body["requests"]))
            for item in body["requests"]:
                doc.apply(item)
            doc.revision += 1
            if self.lose_answer:  # applied, but the answer never arrives
                self.lose_answer = False
                return httpx.Response(500, json={"error": {"code": 500}})
            return httpx.Response(200, json={"documentId": match[1], "replies": []})
        assert request.url.host == "www.googleapis.com"
        if path == "/drive/v3/files" and method == "POST":
            body = json.loads(request.content)
            assert body["mimeType"] == "application/vnd.google-apps.document"
            self.created += 1
            file_id = "new-" + str(self.created)
            self.docs[file_id] = FakeDoc(body["name"], props=body.get("appProperties"))
            self.docs[file_id].parents = body["parents"]
            return httpx.Response(200, json={"id": file_id, "name": body["name"]})
        if path == "/drive/v3/files" and method == "GET":
            q = parse_qs(request.url.query.decode())["q"][0]
            key, value = re.search(r"key='([^']+)' and value='([^']+)'", q).groups()
            found = [
                {"id": i, "name": d.title, "appProperties": d.props}
                for i, d in self.docs.items()
                if d.props.get(key) == value
            ]
            return httpx.Response(200, json={"files": found})
        file_id = path.rsplit("/", 1)[1]
        doc = self.docs.get(file_id)
        if doc is None:
            return httpx.Response(404, json={"error": {"code": 404}})
        if method == "PATCH":
            props = json.loads(request.content)["appProperties"]
            if self.drop_done and props.get("aedrova_edit") == self.drop_done:
                self.drop_done = None
                return httpx.Response(500, json={"error": {"code": 500}})
            for name, value in props.items():  # Drive deletes a property set to null
                if value is None:
                    doc.props.pop(name, None)
                else:
                    doc.props[name] = value
        return httpx.Response(
            200,
            json={"id": file_id, "name": doc.title, "appProperties": doc.props, "trashed": False},
        )

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))

    def batch_updates(self):
        return [r for r in self.seen if r.url.path.endswith(":batchUpdate")]


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def files(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'docs.db'}", Fernet.generate_key().decode())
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


def plan():
    return FakeDoc(
        "Plan",
        [
            ("HEADING_1", "Plan", False),
            ("NORMAL_TEXT", "Intro text", False),
            ("HEADING_2", "Goals", False),
            ("NORMAL_TEXT", "Ship it", False),
            ("NORMAL_TEXT", "One", True),
            ("HEADING_2", "Risks", False),
            ("NORMAL_TEXT", "Late", False),
        ],
    )


def listed(files, google, file_id="d1", origin="picked", account=ME, app="docs", doc=None):
    google.docs[file_id] = doc or plan()
    files.add(WS, file_id, app, "Plan", origin, account, "user-1")


def run(tool, google, input, key=KEY, **extra):
    with google.client() as client:
        return tool.run(client, TOKEN, ME, validate(tool, input), key, **extra)


def section_guard(google, file_id, i, j):
    """The guard over paragraphs i..j: their whole structure, without indices."""

    def plain(value):
        if isinstance(value, dict):
            return {k: plain(v) for k, v in value.items() if k not in {"startIndex", "endIndex"}}
        return [plain(v) for v in value] if isinstance(value, list) else value

    content = google.docs[file_id].json(file_id)["body"]["content"][1:]
    raw = json.dumps([plain(item) for item in content[i:j]], sort_keys=True)
    return hashlib.sha256(raw.encode()).hexdigest()


# ---------------------------------------------------------------- registration


def test_docs_tools_are_registered_with_their_effects_and_risks():
    by_name = {t.name: t for t in tools() if t.provider == "google_docs"}
    assert {n: (t.effect, t.risk) for n, t in by_name.items()} == {
        "google_docs.list_files": ("read", "low"),
        "google_docs.read": ("read", "low"),
        "google_docs.create": ("write", "low"),
        "google_docs.replace_section": ("write", "consequential"),
        "google_docs.append": ("write", "consequential"),
    }
    for name in ("google_docs.replace_section", "google_docs.append"):
        assert by_name[name].risk_for is not None and by_name[name].propose is not None
    assert all(t.scopes <= {"https://www.googleapis.com/auth/drive.file"} for t in by_name.values())
    assert CAP_TEXT == 20000 and CAP_CELLS == 500


def test_card_holds_only_the_named_keys():
    made = card("docs", "d1", "Plan", "https://x", "Google Docs", "proposed", heading="Goals")
    assert made == {
        "app": "docs",
        "file_id": "d1",
        "title": "Plan",
        "url": "https://x",
        "meta": "Google Docs",
        "kind": "proposed",
        "heading": "Goals",
    }
    with pytest.raises(ValueError):
        card("docs", "d1", "Plan", "https://x", "Google Docs", "proposed", body="whole doc")
    with pytest.raises(ValueError):
        card("docs", "d1", "Plan", "https://x", "Google Docs", "draft")


# ---------------------------------------------------------------- shared client


def test_call_maps_401_to_needs_authorization(google):
    with google.client() as client, pytest.raises(Denied, match="^Needs authorization$"):
        call(client, "wrong", "GET", DOCS + "d1")


def test_marker_round_trip_uses_drive_app_properties(google):
    google.docs["d1"] = plan()
    with google.client() as client:
        assert marked(client, TOKEN, "d1", KEY) is False
        mark(client, TOKEN, "d1", KEY)
        assert marked(client, TOKEN, "d1", KEY) is True
        assert marked(client, TOKEN, "d1", "task-1:4") is False
    assert google.docs["d1"].props == {"aedrova_edit": KEY}


# ---------------------------------------------------------------- reads


def test_list_files_shows_only_docs_with_their_state_and_the_folder(files, google, bound):
    listed(files, google, "d1")
    listed(files, google, "d2", origin="created")
    listed(files, google, "d3", account=OTHER)
    listed(files, google, "s1", app="sheets")
    files.add(WS, "d4", "docs", "Gone", "picked", ME, "user-1")
    files.mark_unavailable(WS, "d4")
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")

    result = run(bound("google_docs.list_files"), google, {})

    assert result["folder"] == "Bud files"
    assert [(f["file_id"], f["origin"], f["status"]) for f in result["files"]] == [
        ("d1", "picked", "ready"),
        ("d2", "created", "ready"),
        ("d3", "picked", OTHER_ACCOUNT),
        ("d4", "picked", UNAVAILABLE),
    ]
    assert google.seen == []  # the list is Aedrova's own; Google is not asked


def test_read_returns_the_outline_then_one_section(files, google, bound):
    listed(files, google)
    read = bound("google_docs.read")

    outline = run(read, google, {"file_id": "d1"})
    assert outline["title"] == "Plan"
    assert outline["headings"] == [
        {"level": 1, "text": "Plan"},
        {"level": 2, "text": "Goals"},
        {"level": 2, "text": "Risks"},
    ]
    assert "text" not in outline

    section = run(read, google, {"file_id": "d1", "section": "goals"})
    assert section["section"] == "Goals"
    assert section["text"] == "## Goals\nShip it\n- One"

    whole = run(read, google, {"file_id": "d1", "section": "Plan"})
    assert whole["text"].endswith("## Risks\nLate")  # a level-1 section holds its subsections

    with pytest.raises(Denied, match="isn't in the document"):
        run(read, google, {"file_id": "d1", "section": "Budget"})


def test_read_caps_text_at_20000_characters(files, google, bound):
    long = FakeDoc("Long", [("HEADING_1", "Notes", False), ("NORMAL_TEXT", "x" * 25000, False)])
    listed(files, google, doc=long)
    result = run(bound("google_docs.read"), google, {"file_id": "d1", "section": "Notes"})
    assert len(result["text"]) == CAP_TEXT and result["truncated"] is True


def test_read_of_a_doc_without_headings_returns_its_text(files, google, bound):
    listed(files, google, doc=FakeDoc("Memo", [("NORMAL_TEXT", "Just text", False)]))
    result = run(bound("google_docs.read"), google, {"file_id": "d1"})
    assert result["headings"] == [] and result["text"] == "Just text"


def test_unlisted_and_other_account_files_are_refused_before_google(files, google, bound):
    google.docs["d9"] = plan()
    listed(files, google, "d3", account=OTHER)
    read = bound("google_docs.read")
    with pytest.raises(Denied, match="^" + re.escape(NOT_LISTED) + "$"):
        run(read, google, {"file_id": "d9"})
    with pytest.raises(Denied, match="^" + re.escape(OTHER_ACCOUNT) + "$"):
        run(read, google, {"file_id": "d3"})
    with pytest.raises(Denied, match="^" + re.escape(NOT_LISTED) + "$"):
        bound("google_docs.append").risk_for(WS, {"file_id": "d9", "markdown": "x"})
    assert google.seen == []


def test_a_sheet_id_is_not_read_as_a_doc(files, google, bound):
    listed(files, google, "s1", app="sheets")
    with pytest.raises(Denied, match="not a Google Doc"):
        run(bound("google_docs.read"), google, {"file_id": "s1"})


def test_google_404_marks_the_file_unavailable(files, google, bound):
    files.add(WS, "d1", "docs", "Plan", "picked", ME, "user-1")  # deleted in Google
    with pytest.raises(Denied, match="^" + re.escape(UNAVAILABLE) + "$"):
        run(bound("google_docs.read"), google, {"file_id": "d1"})
    assert files.get(WS, "d1")["available"] == 0


def test_401_from_google_needs_authorization(files, google, bound):
    listed(files, google)
    tool = bound("google_docs.read")
    with google.client() as client, pytest.raises(Denied, match="^Needs authorization$"):
        tool.run(client, "expired", ME, {"file_id": "d1"}, KEY)


# ---------------------------------------------------------------- create


def test_create_needs_a_bud_folder(files, google, bound):
    with pytest.raises(Denied, match=r"^Pick a folder for Bud files first\.$"):
        run(bound("google_docs.create"), google, {"title": "Brief", "markdown": "Hi"})
    assert google.seen == []


def test_create_makes_the_doc_in_the_folder_and_lists_it_as_created(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_docs.create")
    markdown = "# Launch\nWe ship **Friday**.\n\n## Steps\n- Test\n- Ship\n### Notes\nNone"

    result = run(create, google, {"title": "Launch brief", "markdown": markdown})

    doc = google.docs["new-1"]
    assert doc.parents == ["folder-1"] and doc.props["aedrova_create"] == KEY
    assert doc.lines() == [
        ("HEADING_1", "Launch", False),
        ("NORMAL_TEXT", "We ship Friday.", False),
        ("HEADING_2", "Steps", False),
        ("NORMAL_TEXT", "Test", True),
        ("NORMAL_TEXT", "Ship", True),
        ("HEADING_3", "Notes", False),
        ("NORMAL_TEXT", "None", False),
    ]
    [(_, requests)] = google.writes
    bold = [r["updateTextStyle"] for r in requests if "updateTextStyle" in r]
    assert {"startIndex": 16, "endIndex": 22} in [
        b["range"] for b in bold if b["textStyle"].get("bold")
    ]
    row = files.get(WS, "new-1")
    assert (row["origin"], row["app"], row["title"], row["account"]) == (
        "created", "docs", "Launch brief", ME,
    )  # fmt: skip
    assert result["file_id"] == "new-1" and result["key"] == KEY
    assert result["url"] == "https://docs.google.com/document/d/new-1/edit"
    assert result["card"] == {
        "app": "docs",
        "file_id": "new-1",
        "title": "Launch brief",
        "url": "https://docs.google.com/document/d/new-1/edit",
        "meta": "Google Docs",
        "kind": "new",
    }
    with google.client() as client:
        assert create.verify(client, TOKEN, ME, result) is True


def test_create_retry_after_a_crash_does_not_make_a_second_doc(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_docs.create")
    input = {"title": "Brief", "markdown": "Hello"}
    first = run(create, google, input)

    with google.client() as client:
        assert create.find(client, TOKEN, ME, KEY, input)["file_id"] == first["file_id"]
        assert create.find(client, TOKEN, ME, "task-9:1", input) is None
    again = run(create, google, input)

    assert again["file_id"] == first["file_id"] and google.created == 1
    assert len(google.writes) == 1


def test_create_finishes_a_doc_made_before_a_crash(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    google.docs["new-0"] = FakeDoc("Brief", props={"aedrova_create": KEY})
    create = bound("google_docs.create")
    with google.client() as client:
        assert create.find(client, TOKEN, ME, KEY, {"title": "Brief", "markdown": "Hi"}) is None

    result = run(create, google, {"title": "Brief", "markdown": "Hi"})

    assert result["file_id"] == "new-0" and google.created == 0
    assert google.docs["new-0"].lines() == [("NORMAL_TEXT", "Hi", False)]
    assert files.get(WS, "new-0")["origin"] == "created"


# ---------------------------------------------------------------- risk and proposals


def test_edits_to_picked_files_are_consequential_and_created_files_low(files, google, bound):
    listed(files, google, "d1", origin="picked")
    listed(files, google, "d2", origin="created")
    for name in ("google_docs.append", "google_docs.replace_section"):
        tool = bound(name)
        assert tool.risk_for(WS, {"file_id": "d1", "markdown": "x", "section": "Goals"}) == (
            "consequential"
        )
        assert tool.risk_for(WS, {"file_id": "d2", "markdown": "x", "section": "Goals"}) == "low"


def test_propose_replace_shows_the_whole_change_and_guards_the_section(files, google, bound):
    listed(files, google)
    tool = bound("google_docs.replace_section")
    input = {"file_id": "d1", "section": "Goals", "markdown": "Ship it\n- One\n- Two"}

    with google.client() as client:
        made, guard = tool.propose(client, TOKEN, ME, input)

    assert guard == section_guard(google, "d1", 2, 5)
    assert made == {
        "app": "docs",
        "file_id": "d1",
        "title": "Plan",
        "url": "https://docs.google.com/document/d/d1/edit",
        "meta": "Google Docs",
        "kind": "proposed",
        "heading": "Goals",
        "excerpt": [
            {"text": "Ship it", "mark": "same"},
            {"text": "- One", "mark": "same"},
            {"text": "- Two", "mark": "added"},
        ],
    }
    assert "Intro text" not in json.dumps(made) and "Late" not in json.dumps(made)
    assert google.writes == []


def test_propose_append_shows_the_added_text(files, google, bound):
    listed(files, google)
    with google.client() as client:
        made, guard = bound("google_docs.append").propose(
            client, TOKEN, ME, {"file_id": "d1", "markdown": "## Next\nMore"}
        )
    assert made["kind"] == "proposed" and made["excerpt"] == [
        {"text": "## Next", "mark": "added"},
        {"text": "More", "mark": "added"},
    ]
    assert guard == section_guard(google, "d1", 5, 7)


def test_a_21000_character_change_is_refused(files, google, bound):
    listed(files, google)
    tool = bound("google_docs.append")
    with google.client() as client, pytest.raises(Denied) as refused:
        tool.propose(client, TOKEN, ME, {"file_id": "d1", "markdown": "y" * 21000})
    assert str(refused.value) == (
        "That change is too long to approve at once. Split it into smaller edits."
    )


# ---------------------------------------------------------------- edits


def test_replace_section_with_its_guard_edits_marks_and_verifies(files, google, bound):
    listed(files, google)
    tool = bound("google_docs.replace_section")
    input = {"file_id": "d1", "section": "Goals", "markdown": "Ship **now**\n- Two"}
    with google.client() as client:
        _, guard = tool.propose(client, TOKEN, ME, input)

    result = run(tool, google, input, guard=guard)

    assert google.docs["d1"].lines() == [
        ("HEADING_1", "Plan", False),
        ("NORMAL_TEXT", "Intro text", False),
        ("HEADING_2", "Goals", False),
        ("NORMAL_TEXT", "Ship now", False),
        ("NORMAL_TEXT", "Two", True),
        ("HEADING_2", "Risks", False),
        ("NORMAL_TEXT", "Late", False),
    ]
    assert google.docs["d1"].props["aedrova_edit"] == KEY
    assert result["card"]["kind"] == "edited" and result["card"]["heading"] == "Goals"
    assert result["card"]["excerpt"] == [
        {"text": "Ship it", "mark": "removed"},
        {"text": "- One", "mark": "removed"},
        {"text": "Ship now", "mark": "added"},
        {"text": "- Two", "mark": "added"},
    ]
    with google.client() as client:
        assert tool.verify(client, TOKEN, ME, result) is True
        assert tool.find(client, TOKEN, ME, KEY, input)["file_id"] == "d1"


def test_replace_the_last_section_leaves_no_empty_paragraph(files, google, bound):
    listed(files, google, origin="created")
    run(bound("google_docs.replace_section"), google,
        {"file_id": "d1", "section": "Risks", "markdown": "None\nReally"})  # fmt: skip
    assert google.docs["d1"].lines()[-3:] == [
        ("HEADING_2", "Risks", False),
        ("NORMAL_TEXT", "None", False),
        ("NORMAL_TEXT", "Really", False),
    ]


def test_replace_a_heading_with_no_body_at_the_end(files, google, bound):
    doc = FakeDoc("T", [("NORMAL_TEXT", "Intro", False), ("HEADING_1", "End", False)])
    listed(files, google, origin="created", doc=doc)
    run(bound("google_docs.replace_section"), google,
        {"file_id": "d1", "section": "End", "markdown": "- Done"})  # fmt: skip
    assert google.docs["d1"].lines() == [
        ("NORMAL_TEXT", "Intro", False),
        ("HEADING_1", "End", False),
        ("NORMAL_TEXT", "Done", True),
    ]


def test_a_stale_guard_writes_nothing(files, google, bound):
    listed(files, google)
    tool = bound("google_docs.replace_section")
    input = {"file_id": "d1", "section": "Goals", "markdown": "New"}
    with google.client() as client:
        _, guard = tool.propose(client, TOKEN, ME, input)
    google.docs["d1"].units[-2][0] = "X"  # edited in Google, but outside Goals
    run(tool, google, input, guard=guard, key="task-1:4")  # still fine
    assert len(google.writes) == 1

    input = {"file_id": "d1", "section": "Goals", "markdown": "Newer"}
    with google.client() as client:
        _, guard = tool.propose(client, TOKEN, ME, input)
    units = google.docs["d1"].units
    units[units.index(["N", None])][0] = "Z"  # someone edited Goals after the preview

    with pytest.raises(Stale):
        run(tool, google, input, guard=guard, key="task-1:5")
    assert len(google.writes) == 1


def test_retry_after_a_crash_finds_the_marker_and_does_not_write_twice(files, google, bound):
    listed(files, google, origin="created")
    append = bound("google_docs.append")
    input = {"file_id": "d1", "markdown": "More"}
    run(append, google, input)
    assert len(google.writes) == 1

    again = run(append, google, input)

    assert len(google.writes) == 1 and again["file_id"] == "d1"
    assert google.docs["d1"].lines()[-1] == ("NORMAL_TEXT", "More", False)


def test_append_on_a_created_file_adds_at_the_end(files, google, bound):
    listed(files, google, origin="created")
    result = run(bound("google_docs.append"), google,
                 {"file_id": "d1", "markdown": "## Next\n- **Go**"})  # fmt: skip
    assert google.docs["d1"].lines()[-3:] == [
        ("NORMAL_TEXT", "Late", False),
        ("HEADING_2", "Next", False),
        ("NORMAL_TEXT", "Go", True),
    ]
    assert result["card"]["kind"] == "edited"
    assert result["card"]["excerpt"] == [
        {"text": "## Next", "mark": "added"},
        {"text": "- Go", "mark": "added"},
    ]


def test_append_with_a_stale_guard_writes_nothing(files, google, bound):
    listed(files, google)
    tool = bound("google_docs.append")
    input = {"file_id": "d1", "markdown": "More"}
    with google.client() as client:
        _, guard = tool.propose(client, TOKEN, ME, input)
    google.docs["d1"].units[-2][0] = "X"  # "Late" became "LatX"
    with pytest.raises(Stale):
        run(tool, google, input, guard=guard)
    assert google.writes == []


def test_text_indices_count_utf16_units(files, google, bound):
    listed(files, google, origin="created")
    run(bound("google_docs.append"), google, {"file_id": "d1", "markdown": "🚀 **go**"})
    [(_, requests)] = google.writes
    bold = [
        r["updateTextStyle"]["range"]
        for r in requests
        if "updateTextStyle" in r and r["updateTextStyle"]["textStyle"].get("bold")
    ]
    insert = next(r["insertText"] for r in requests if "insertText" in r)
    start = insert["location"]["index"] + 1  # after the newline that opens the paragraph
    assert bold == [{"startIndex": start + 3, "endIndex": start + 5}]


# ---------------------------------------------------------------- only changed lines are rewritten


def sectioned(body, *, last=False):
    """A doc whose "Goals" section holds ``body`` lines, followed by "Risks" unless ``last``."""
    head = [("HEADING_1", "Plan", False), ("NORMAL_TEXT", "Intro", False),
            ("HEADING_2", "Goals", False)]  # fmt: skip
    tail = [] if last else [("HEADING_2", "Risks", False), ("NORMAL_TEXT", "Late", False)]
    return FakeDoc("Plan", head + [("NORMAL_TEXT", line, False) for line in body] + tail)


def kept(doc, before, text, *, newline=True):
    """True when every unit of the paragraph reading ``text`` is one the doc had before the
    write: its characters, and so their links, styles and comments, were never deleted."""
    [(start, end)] = [(s, e) for s, e, t, _ in doc.paragraphs() if t == text]
    units = doc.units[start - 1 : end - 1 if newline else end - 2]
    return all(any(u is b for b in before) for u in units)


def replace_in(files, google, bound, doc, markdown, section="Goals"):
    listed(files, google, doc=doc)
    tool = bound("google_docs.replace_section")
    input = {"file_id": "d1", "section": section, "markdown": markdown}
    with google.client() as client:
        _, guard = tool.propose(client, TOKEN, ME, input)
    before = list(doc.units)
    run(tool, google, input, guard=guard)
    read = run(bound("google_docs.read"), google, {"file_id": "d1", "section": section})
    assert read["text"] == "## " + section + "\n" + markdown  # exactly the approved text
    with google.client() as client:
        assert tool.find(client, TOKEN, ME, KEY, input)["file_id"] == "d1"
    [(_, requests)] = google.writes
    return before, requests


def test_replace_changing_the_middle_line_keeps_the_first_and_last(files, google, bound):
    doc = sectioned(["First", "Middle", "Last"])
    before, requests = replace_in(files, google, bound, doc, "First\nCentre\nLast")
    assert kept(doc, before, "First") and kept(doc, before, "Last")
    assert not kept(doc, before, "Centre")
    assert kept(doc, before, "Risks") and kept(doc, before, "Late")
    [delete] = [r["deleteContentRange"]["range"] for r in requests if "deleteContentRange" in r]
    first, middle = [(s, e) for s, e, t, _ in sectioned(["First", "Middle", "Last"]).paragraphs()
                     if t in {"First", "Middle"}]  # fmt: skip
    assert delete == {"startIndex": middle[0], "endIndex": middle[1]}
    assert doc.lines()[3:6] == [("NORMAL_TEXT", t, False) for t in ("First", "Centre", "Last")]


@pytest.mark.parametrize(
    ("markdown", "untouched"),
    [
        ("First\nMiddle\nLast\nMore", ["First", "Middle", "Last"]),  # pure append
        ("First\nLast", ["First", "Last"]),  # pure deletion
        ("Start\nMiddle\nEnd", ["Middle"]),  # first and last lines changed
        ("Zero\nFirst\nMiddle\nLast", ["First", "Middle", "Last"]),  # added before the first
        ("A\nB\nC", []),  # every line changed: a whole rewrite
    ],
)
def test_replace_rewrites_only_the_changed_lines(files, google, bound, markdown, untouched):
    doc = sectioned(["First", "Middle", "Last"])
    before, _ = replace_in(files, google, bound, doc, markdown)
    for text in untouched:
        assert kept(doc, before, text), text
    for text in set(markdown.splitlines()) - set(untouched):
        assert not kept(doc, before, text), text
    assert kept(doc, before, "Risks")


@pytest.mark.parametrize(
    ("markdown", "untouched"),
    [
        ("First\nMiddle\nEnd", ["First", "Middle"]),
        ("First\nMiddle", ["First", "Middle"]),  # the doc's last paragraph removed
        ("First\nMiddle\nLast\nMore", ["First", "Middle"]),
        ("Start\nMiddle\nEnd", ["Middle"]),
    ],
)
def test_replace_in_the_last_section_never_deletes_the_final_newline(
    files, google, bound, markdown, untouched
):
    doc = sectioned(["First", "Middle", "Last"], last=True)
    before, _ = replace_in(files, google, bound, doc, markdown)
    for text in untouched:
        assert kept(doc, before, text), text
    if "Last" in markdown:  # appending after it hands its newline to the new line
        assert kept(doc, before, "Last", newline=False)
    assert all(style == {"named": "NORMAL_TEXT", "bullet": False}
               for _, _, t, style in doc.paragraphs() if not t)  # fmt: skip


def test_replace_next_to_a_table_keeps_the_paragraph_a_table_needs(files, google, bound):
    doc = FakeDoc("Plan", [("HEADING_2", "Goals", False), ("NORMAL_TEXT", "First", False),
                           ("NORMAL_TEXT", "Old", True), ("TABLE", "Owner", False),
                           ("NORMAL_TEXT", "Last", False)])  # fmt: skip
    before, _ = replace_in(files, google, bound, doc, "First\nNew\n[table] Owner\nLast")
    assert kept(doc, before, "First") and kept(doc, before, "Owner") and kept(doc, before, "Last")
    assert ("NORMAL_TEXT", "New", False) in doc.lines()

    google.writes.clear()
    doc = FakeDoc("Plan", [("HEADING_2", "Goals", False), ("NORMAL_TEXT", "First", False),
                           ("NORMAL_TEXT", "Old", True), ("TABLE", "Owner", False),
                           ("NORMAL_TEXT", "Last", False)])  # fmt: skip
    before, _ = replace_in(files, google, bound, doc, "First\n[table] Owner\nLast\nMore")
    assert kept(doc, before, "Owner") and kept(doc, before, "Last", newline=False)
    assert ("NORMAL_TEXT", "", False) in doc.lines()  # Old's text gone, the paragraph stays

    google.writes.clear()
    doc = FakeDoc("Plan", [("HEADING_2", "Goals", False), ("NORMAL_TEXT", "First", False),
                           ("TABLE", "Owner", False), ("NORMAL_TEXT", "Last", False)])  # fmt: skip
    before, _ = replace_in(files, google, bound, doc, "First\nAdded\n[table] Owner\nLast")
    assert kept(doc, before, "Owner") and kept(doc, before, "Last")
    assert kept(doc, before, "First", newline=False)


def kept_lines(doc, before, section="Goals"):
    """The section's lines whose every unit the doc had before the write, in order."""
    found, inside = [], False
    for start, end, text, style in doc.paragraphs():
        if style["named"].startswith("HEADING"):
            inside = text == section
            continue
        units = doc.units[start - 1 : end - 2]  # an appended line may take the last newline
        if inside and text and all(any(u is b for b in before) for u in units):
            found.append(text)
    return found


def card_same(files, google, bound, doc, markdown):
    listed(files, google, doc=doc)
    with google.client() as client:
        made, _ = bound("google_docs.replace_section").propose(
            client, TOKEN, ME, {"file_id": "d1", "section": "Goals", "markdown": markdown}
        )
    return [m["text"] for m in made["excerpt"] if m["mark"] == "same"]


@pytest.mark.parametrize(
    ("body", "markdown"),
    [
        (["p", "x", "p", "q"], "p\nq\nx"),  # duplicates
        (["a", "b", "c"], "c\na\nb"),  # reordered
        (["a", "b", "c"], "b\nc\na"),
        (["p", "p", "x", "p"], "x\np\np\np"),
    ],
)
@pytest.mark.parametrize("last", [False, True])
def test_the_lines_kept_are_exactly_the_cards_unchanged_lines(
    files, google, bound, body, markdown, last
):
    same = card_same(files, google, bound, sectioned(body, last=last), markdown)
    doc = sectioned(body, last=last)
    before, _ = replace_in(files, google, bound, doc, markdown)
    assert same and kept_lines(doc, before) == same


def test_a_line_that_reads_like_an_image_or_table_keeps_the_real_one(files, google, bound):
    markdown = "See [image]\nNew\n[image]\n[table] Owner"
    excerpt = card_same(files, google, bound, rich(), markdown)
    assert excerpt == ["See [image]", "[image]", "[table] Owner"]
    doc = rich()
    before = list(doc.units)
    listed(files, google, doc=doc)
    run(bound("google_docs.replace_section"), google,
        {"file_id": "d1", "section": "Goals", "markdown": markdown})  # fmt: skip
    images = [u for u in doc.units if u[0] == IMAGE]
    assert len(images) == 2 and all(any(u is b for b in before) for u in images)
    assert kept(doc, before, "Owner")


def test_removing_a_table_just_before_another_never_cuts_into_it(files, google, bound):
    def doc():
        return FakeDoc("Plan", [("HEADING_2", "Goals", False), ("NORMAL_TEXT", "First", False),
                                ("TABLE", "Gone", False), ("TABLE", "Stay", False),
                                ("NORMAL_TEXT", "Last", False)])  # fmt: skip

    for markdown in ("First\n[table] Stay\nLast", "First\nNew\n[table] Stay\nLast"):
        google.writes.clear()
        d = doc()
        before, _ = replace_in(files, google, bound, d, markdown)
        assert kept(d, before, "Stay") and kept(d, before, "Last")
        assert kept(d, before, "First", newline="New" not in markdown)


def test_a_change_wedged_between_two_tables_is_refused_before_the_card(files, google, bound):
    doc = FakeDoc("Plan", [("HEADING_2", "Goals", False), ("TABLE", "One", False),
                           ("TABLE", "Gone", False), ("TABLE", "Two", False),
                           ("NORMAL_TEXT", "Last", False)])  # fmt: skip
    listed(files, google, doc=doc)
    input = {"file_id": "d1", "section": "Goals",
             "markdown": "[table] One\n[table] Two\nLast"}  # fmt: skip
    with pytest.raises(Denied, match="between these tables"), google.client() as client:
        bound("google_docs.replace_section").propose(client, TOKEN, ME, input)
    assert google.writes == []


def test_replace_counts_utf16_units_around_unchanged_lines(files, google, bound):
    doc = sectioned(["🚀 First é", "Middle 👍🏽", "Last 🎉"])
    before, _ = replace_in(files, google, bound, doc, "🚀 First é\nCentre 🧪 ok\nLast 🎉\n👋 bye")
    assert kept(doc, before, "🚀 First é") and kept(doc, before, "Last 🎉", newline=False)
    assert kept(doc, before, "Risks") and kept(doc, before, "Late")


def test_unchanged_links_survive_a_replace(files, google, bound):
    doc = sectioned(["First", "Middle", "Last"])
    for unit in doc.units:
        if unit[0] != "\n":
            unit[1] = "link"  # a link or comment anchored on every character
    replace_in(files, google, bound, doc, "First\nCentre\nLast")
    links = {t: {u[1] for u in doc.units[s - 1 : e - 2]} for s, e, t, _ in doc.paragraphs()}
    assert links["First"] == links["Last"] == {"link"}
    assert links["Centre"] == {None}


# ---------------------------------------------------------------- crash between write and marker


def crash_after_write(google, tool, input):
    """Run once with the done-marker PATCH failing, as if the worker died after the write."""
    google.drop_done = KEY
    with pytest.raises(Denied):
        run(tool, google, input)
    assert google.drop_done is None  # the write went through; only the marker was lost


def test_create_retry_after_a_lost_marker_fills_the_doc_once(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_docs.create")
    input = {"title": "Brief", "markdown": "# Brief\nHello"}
    crash_after_write(google, create, input)

    again = run(create, google, input)

    assert again["file_id"] == "new-1" and google.created == 1 and len(google.writes) == 1
    assert google.docs["new-1"].lines() == [
        ("HEADING_1", "Brief", False),
        ("NORMAL_TEXT", "Hello", False),
    ]
    assert google.docs["new-1"].props["aedrova_edit"] == KEY


def test_create_find_after_a_lost_marker_marks_the_filled_doc(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_docs.create")
    input = {"title": "Brief", "markdown": "Hello"}
    crash_after_write(google, create, input)
    with google.client() as client:
        assert create.find(client, TOKEN, ME, KEY, input)["file_id"] == "new-1"
        assert create.verify(client, TOKEN, ME, {"file_id": "new-1", "key": KEY}) is True


def test_append_retry_after_a_lost_marker_appends_once(files, google, bound):
    listed(files, google, origin="created")
    append = bound("google_docs.append")
    input = {"file_id": "d1", "markdown": "More"}
    crash_after_write(google, append, input)

    run(append, google, input)

    assert len(google.writes) == 1
    assert [t for _, t, _ in google.docs["d1"].lines()].count("More") == 1
    assert google.docs["d1"].props["aedrova_edit"] == KEY


def test_replace_retry_after_a_lost_marker_writes_once(files, google, bound):
    listed(files, google, origin="created")
    tool = bound("google_docs.replace_section")
    input = {"file_id": "d1", "section": "Goals", "markdown": "Ship now"}
    crash_after_write(google, tool, input)

    run(tool, google, input)

    assert len(google.writes) == 1
    assert google.docs["d1"].lines()[2:4] == [
        ("HEADING_2", "Goals", False),
        ("NORMAL_TEXT", "Ship now", False),
    ]


def test_find_after_a_lost_marker_reports_the_landed_edit(files, google, bound):
    listed(files, google, origin="created")
    append = bound("google_docs.append")
    input = {"file_id": "d1", "markdown": "More"}
    crash_after_write(google, append, input)
    with google.client() as client:
        assert append.find(client, TOKEN, ME, KEY, input)["file_id"] == "d1"
        assert append.verify(client, TOKEN, ME, {"file_id": "d1", "key": KEY}) is True
    assert len(google.writes) == 1


def test_a_write_that_never_landed_is_made_on_retry(files, google, bound):
    listed(files, google, origin="created")
    append = bound("google_docs.append")
    input = {"file_id": "d1", "markdown": "More"}
    google.status[":batchUpdate"] = 500
    with pytest.raises(Denied):
        run(append, google, input)
    assert google.docs["d1"].props["aedrova_edit"].startswith("pending:")
    del google.status[":batchUpdate"]

    run(append, google, input)

    assert len(google.writes) == 1 and google.docs["d1"].lines()[-1][1] == "More"


# ---------------------------------------------------------------- what a replacement deletes


def rich():
    return FakeDoc(
        "Plan",
        [
            ("HEADING_1", "Plan", False),
            ("NORMAL_TEXT", "Intro text", False),
            ("HEADING_2", "Goals", False),
            ("NORMAL_TEXT", "See " + IMAGE, False),
            ("NORMAL_TEXT", IMAGE, False),
            ("TABLE", "Owner", False),
            ("HEADING_2", "Risks", False),
            ("NORMAL_TEXT", "Late", False),
        ],
    )


def test_the_card_shows_images_and_tables_the_replacement_removes(files, google, bound):
    listed(files, google, doc=rich())
    input = {"file_id": "d1", "section": "Goals", "markdown": "Plain"}
    with google.client() as client:
        made, _ = bound("google_docs.replace_section").propose(client, TOKEN, ME, input)
    assert made["excerpt"] == [
        {"text": "See [image]", "mark": "removed"},
        {"text": "[image]", "mark": "removed"},
        {"text": "[table] Owner", "mark": "removed"},
        {"text": "Plain", "mark": "added"},
    ]


def test_an_image_added_after_the_preview_makes_the_write_stale(files, google, bound):
    listed(files, google)
    tool = bound("google_docs.replace_section")
    input = {"file_id": "d1", "section": "Goals", "markdown": "Plain"}
    with google.client() as client:
        _, guard = tool.propose(client, TOKEN, ME, input)
    units = google.docs["d1"].units
    units.insert(units.index(["S", None]), [IMAGE, "img-new"])  # text alone reads the same

    with pytest.raises(Stale):
        run(tool, google, input, guard=guard)
    assert google.writes == []


def test_text_added_before_the_section_does_not_make_it_stale(files, google, bound):
    listed(files, google)
    tool = bound("google_docs.replace_section")
    input = {"file_id": "d1", "section": "Goals", "markdown": "Plain"}
    with google.client() as client:
        _, guard = tool.propose(client, TOKEN, ME, input)
    units = google.docs["d1"].units
    units[units.index(["I", None]) : units.index(["I", None])] = [["A", None], ["b", None]]

    run(tool, google, input, guard=guard)

    assert len(google.writes) == 1


# ---------------------------------------------------------------- refused or unclear writes


def human_edit(google, file_id="d1"):
    """Someone types in the doc: its text and revision change, nothing of ours is added."""
    doc = google.docs[file_id]
    doc.units[doc.units.index(["I", None])][0] = "i"
    doc.revision += 1


def test_a_refused_write_then_a_human_edit_is_never_reported_done(files, google, bound):
    listed(files, google, origin="created")
    append = bound("google_docs.append")
    input = {"file_id": "d1", "markdown": "More"}
    google.status[":batchUpdate"] = 400  # for example the revision moved: nothing written
    with pytest.raises(Denied) as refused:
        run(append, google, input)
    assert not isinstance(refused.value, Uncertain)
    del google.status[":batchUpdate"]
    assert "aedrova_edit" not in google.docs["d1"].props  # the pending marker is cleared
    human_edit(google)

    with google.client() as client:
        with pytest.raises(Uncertain):  # resuming cannot prove it was not made
            append.find(client, TOKEN, ME, KEY, input)
        assert append.verify(client, TOKEN, ME, {"file_id": "d1", "key": KEY}) is False
    assert google.writes == []


def test_an_unclear_write_with_our_text_absent_is_not_counted(files, google, bound):
    listed(files, google, origin="created")
    tool = bound("google_docs.replace_section")
    input = {"file_id": "d1", "section": "Goals", "markdown": "Ship now"}
    google.status[":batchUpdate"] = 500
    with pytest.raises(Uncertain):
        run(tool, google, input)
    del google.status[":batchUpdate"]
    assert google.docs["d1"].props["aedrova_edit"].startswith("pending:")
    human_edit(google)  # the revision moved, but not because of us

    with google.client() as client:
        with pytest.raises(Uncertain):  # resuming cannot prove it was not made
            tool.find(client, TOKEN, ME, KEY, input)
        assert tool.verify(client, TOKEN, ME, {"file_id": "d1", "key": KEY}) is False
    assert google.writes == []


def test_an_unclear_write_with_our_text_present_is_landed(files, google, bound):
    listed(files, google, origin="created")
    append = bound("google_docs.append")
    input = {"file_id": "d1", "markdown": "## Next\n- Go"}
    google.lose_answer = True
    with pytest.raises(Uncertain):
        run(append, google, input)
    human_edit(google)  # an edit elsewhere does not hide our text

    with google.client() as client:
        assert append.find(client, TOKEN, ME, KEY, input)["file_id"] == "d1"
        assert append.verify(client, TOKEN, ME, {"file_id": "d1", "key": KEY}) is True
    run(append, google, input)

    assert len(google.writes) == 1
    assert [t for _, t, _ in google.docs["d1"].lines()].count("Next") == 1


RESUMED = [
    ("google_docs.append", {"file_id": "d1", "markdown": "More"}),
    ("google_docs.replace_section", {"file_id": "d1", "section": "Goals", "markdown": "Ship now"}),
]


def unclear_write(google, tool, input):
    """A write whose answer never came, and that Google did not make: the pending marker
    stays on the unchanged file."""
    google.status[":batchUpdate"] = 500
    with pytest.raises(Uncertain):
        run(tool, google, input)
    del google.status[":batchUpdate"]
    assert google.docs["d1"].props["aedrova_edit"].startswith("pending:")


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
    google.docs["d1"].props["aedrova_edit"] = "task-9:1"  # another write since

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
