"""Google Slides tools: the file list decides access and risk, approvals show the whole slide
change (images and tables included), a stale preview writes nothing, and a retry never writes
twice. All Google calls are mocked."""

import copy
import json
import re
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from cryptography.fernet import Fernet

from aedrova_site.bud_tools import google_slides, registry, tools, validate
from aedrova_site.bud_tools.google import CAP_TEXT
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
MIME = "application/vnd.google-apps.presentation"
LAYOUTS = {"TITLE": ("CENTERED_TITLE", "SUBTITLE"), "TITLE_AND_BODY": ("TITLE", "BODY")}


# ---------------------------------------------------------------- a small fake Google


def shape(object_id, text="", placeholder=None, bullets=False, links=()):
    """A shape; ``links`` names lines of its text that carry a link (or other text style)."""
    spans, lines, at, k = [], text.split("\n"), 0, 0
    for line in links:  # each link on the next line reading it, so repeated lines work
        while lines[k] != line:
            at, k = at + u16(lines[k]) + 1, k + 1
        spans.append([at, at + u16(line)])
        at, k = at + u16(line) + 1, k + 1
    return {"id": object_id, "kind": "shape", "placeholder": placeholder, "text": text,
            "bullets": bullets, "x": 0, "links": spans}  # fmt: skip


def u16(text):
    return len(text.encode("utf-16-le")) // 2


def at16(text, index):
    """The Python index of a UTF-16 index into ``text``; refuses one inside a surrogate pair."""
    for i in range(len(text) + 1):
        if u16(text[:i]) == index:
            return i
    raise AssertionError("Index " + str(index) + " splits a character")


def linked(el):
    """The text under each link of a shape."""
    text = el["text"] + "\n"
    return [text[at16(text, a) : at16(text, b)] for a, b in el["links"]]


def thing(object_id, kind, text=""):
    return {"id": object_id, "kind": kind, "placeholder": None, "text": text, "x": 0}


def _text(text):
    """Text as Slides returns it: UTF-16 indices, and no startIndex when it is 0."""
    elements, at = [], 0
    for line in text.split("\n"):
        end = at + u16(line) + 1
        span = {"startIndex": at, "endIndex": end} if at else {"endIndex": end}
        elements.append({**span, "paragraphMarker": {"style": {}}})
        elements.append({**span, "textRun": {"content": line + "\n"}})
        at = end
    return {"textElements": elements}


class FakeDeck:
    """A deck as slides of elements; JSON as presentations.get returns it."""

    def __init__(self, title, slides=None, props=None):
        self.title, self.revision, self.props = title, 1, dict(props or {})
        self.gets = 0
        if slides is None:  # what Drive makes: one title slide with empty placeholders
            slides = [{"id": "p", "elements": [shape("p_t", placeholder="CENTERED_TITLE"),
                                              shape("p_s", placeholder="SUBTITLE")]}]  # fmt: skip
        self.slides = slides

    def _element(self, el):
        result = {
            "objectId": el["id"],
            "size": {"width": {"magnitude": 100, "unit": "EMU"}},
            "transform": {"translateX": el["x"], "unit": "EMU"},
        }
        if el["kind"] == "shape":
            body = {"shapeType": "TEXT_BOX"}
            if el["placeholder"]:
                body["placeholder"] = {"type": el["placeholder"], "index": 0}
            if el["text"]:
                body["text"] = _text(el["text"])
            result["shape"] = body
        elif el["kind"] == "image":  # Google's image links change on every read
            result["image"] = {"contentUrl": "https://lh3.example/" + str(self.gets)}
        elif el["kind"] == "table":
            cell = {"text": _text(el["text"])}
            result["table"] = {"rows": 1, "columns": 1, "tableRows": [{"tableCells": [cell]}]}
        else:
            result[el["kind"]] = {}
        return result

    def json(self, file_id):
        self.gets += 1
        return {
            "presentationId": file_id,
            "title": self.title,
            "revisionId": "rev-" + str(self.revision),
            "slides": [
                {"objectId": s["id"], "pageElements": [self._element(e) for e in s["elements"]]}
                for s in self.slides
            ],
        }

    def lines(self):
        """Each slide as (title, body lines), read from its placeholders."""
        result = []
        for s in self.slides:
            title = next((e["text"] for e in s["elements"]
                          if e["placeholder"] in {"TITLE", "CENTERED_TITLE"}), None)  # fmt: skip
            body = next((e["text"] for e in s["elements"]
                         if e["placeholder"] in {"BODY", "SUBTITLE"}), "")  # fmt: skip
            result.append((title, [line for line in body.split("\n") if line]))
        return result

    def find(self, object_id):
        for s in self.slides:
            for e in s["elements"]:
                if e["id"] == object_id:
                    return e
        raise AssertionError("No object " + object_id)

    def ids(self):
        return {s["id"] for s in self.slides} | {
            e["id"] for s in self.slides for e in s["elements"]
        }

    def apply(self, request):
        if "createSlide" in request:
            r = request["createSlide"]
            assert r["objectId"] not in self.ids()
            kinds = LAYOUTS[r["slideLayoutReference"]["predefinedLayout"]]
            mapped = {m["layoutPlaceholder"]["type"]: m["objectId"]
                      for m in r.get("placeholderIdMappings", ())}  # fmt: skip
            elements = [shape(mapped.get(k, r["objectId"] + k), placeholder=k) for k in kinds]
            assert not {e["id"] for e in elements} & self.ids()
            at = r.get("insertionIndex", len(self.slides))
            self.slides.insert(at, {"id": r["objectId"], "elements": elements})
        elif "insertText" in request:
            r = request["insertText"]
            el, at = self.find(r["objectId"]), r.get("insertionIndex", 0)
            assert el["kind"] == "shape" and r["text"]
            i, size = at16(el["text"], at), u16(r["text"])
            el["text"] = el["text"][:i] + r["text"] + el["text"][i:]
            el["links"] = [[a + size if at <= a else a, b + size if at < b else b]
                           for a, b in el.get("links", ())]  # fmt: skip
        elif "deleteText" in request:
            r = request["deleteText"]
            el, span = self.find(r["objectId"]), r["textRange"]
            if span == {"type": "ALL"}:
                assert el["text"]
                el["text"], el["bullets"], el["links"] = "", False, []
            else:
                assert span["type"] == "FIXED_RANGE" and set(span) == {"type", "startIndex",
                                                                       "endIndex"}  # fmt: skip
                a, b = span["startIndex"], span["endIndex"]
                assert 0 <= a < b <= u16(el["text"])  # never the text's own last newline
                el["text"] = el["text"][: at16(el["text"], a)] + el["text"][at16(el["text"], b) :]

                def moved(x):
                    return x if x <= a else a if x <= b else x - (b - a)

                el["links"] = [[moved(x), moved(y)] for x, y in el.get("links", ())
                               if moved(x) < moved(y)]  # fmt: skip
        elif "createParagraphBullets" in request:
            r = request["createParagraphBullets"]
            assert r["textRange"]["type"] in {"ALL", "FIXED_RANGE"}
            self.find(r["objectId"])["bullets"] = True
        elif "deleteObject" in request:
            object_id = request["deleteObject"]["objectId"]
            before = self.ids()
            self.slides = [s for s in self.slides if s["id"] != object_id]
            for s in self.slides:
                s["elements"] = [e for e in s["elements"] if e["id"] != object_id]
            assert object_id in before
        else:
            raise AssertionError("Unexpected Slides request " + json.dumps(request))


class FakeGoogle:
    def __init__(self):
        self.decks, self.seen, self.writes, self.status = {}, [], [], {}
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
        if request.url.host == "slides.googleapis.com":
            match = re.fullmatch(r"/v1/presentations/([^/:]+)(:batchUpdate)?", path)
            deck = self.decks.get(match[1])
            if deck is None:
                return httpx.Response(404, json={"error": {"code": 404}})
            if method == "GET":
                return httpx.Response(200, json=deck.json(match[1]))
            body = json.loads(request.content)
            required = (body.get("writeControl") or {}).get("requiredRevisionId")
            if required != "rev-" + str(deck.revision):
                return httpx.Response(400, json={"error": {"code": 400}})
            slides = copy.deepcopy(deck.slides)
            try:
                for item in body["requests"]:
                    deck.apply(item)
            except (AssertionError, KeyError):
                deck.slides = slides  # a batch is all or nothing
                return httpx.Response(400, json={"error": {"code": 400}})
            self.writes.append((match[1], body["requests"]))
            deck.revision += 1
            if self.lose_answer:  # applied, but the answer never arrives
                self.lose_answer = False
                return httpx.Response(500, json={"error": {"code": 500}})
            return httpx.Response(200, json={"presentationId": match[1], "replies": []})
        assert request.url.host == "www.googleapis.com"
        if path == "/drive/v3/files" and method == "POST":
            body = json.loads(request.content)
            assert body["mimeType"] == MIME
            self.created += 1
            file_id = "new-" + str(self.created)
            self.decks[file_id] = FakeDeck(body["name"], props=body.get("appProperties"))
            self.decks[file_id].parents = body["parents"]
            return httpx.Response(200, json={"id": file_id, "name": body["name"]})
        if path == "/drive/v3/files" and method == "GET":
            q = parse_qs(request.url.query.decode())["q"][0]
            key, value = re.search(r"key='([^']+)' and value='([^']+)'", q).groups()
            found = [
                {"id": i, "name": d.title, "appProperties": d.props}
                for i, d in self.decks.items()
                if d.props.get(key) == value
            ]
            return httpx.Response(200, json={"files": found})
        file_id = path.rsplit("/", 1)[1]
        deck = self.decks.get(file_id)
        if deck is None:
            return httpx.Response(404, json={"error": {"code": 404}})
        if method == "PATCH":
            props = json.loads(request.content)["appProperties"]
            if self.drop_done and props.get("aedrova_edit") == self.drop_done:
                self.drop_done = None
                return httpx.Response(500, json={"error": {"code": 500}})
            for name, value in props.items():
                if value is None:
                    deck.props.pop(name, None)
                else:
                    deck.props[name] = value
        return httpx.Response(200, json={"id": file_id, "name": deck.title,
                                         "appProperties": deck.props})  # fmt: skip

    def client(self):
        return httpx.Client(transport=httpx.MockTransport(self))


# ---------------------------------------------------------------- fixtures


@pytest.fixture
def files(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'slides.db'}", Fernet.generate_key().decode())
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


def pitch():
    return FakeDeck(
        "Pitch",
        [
            {"id": "s1", "elements": [shape("s1t", "Pitch", "CENTERED_TITLE"),
                                      shape("s1b", "Q1 plan", "SUBTITLE")]},
            {"id": "s2", "elements": [shape("s2t", "Goals", "TITLE"),
                                      shape("s2b", "Ship it\nGrow", "BODY", bullets=True)]},
            {"id": "s3", "elements": [shape("s3t", "Risks", "TITLE"),
                                      shape("s3b", "Late", "BODY", bullets=True)]},
        ],
    )  # fmt: skip


def rich():
    deck = pitch()
    deck.slides[1]["elements"] += [
        thing("img1", "image"),
        thing("tbl1", "table", "Owner"),
        thing("ch1", "sheetsChart"),
        thing("vid1", "video"),
        shape("box1"),
        shape("note1", "See notes"),
        shape("num1", placeholder="SLIDE_NUMBER"),
    ]
    return deck


def listed(files, google, file_id="p1", origin="picked", account=ME, app="slides", deck=None):
    google.decks[file_id] = deck or pitch()
    files.add(WS, file_id, app, "Pitch", origin, account, "user-1")


def run(tool, google, input, key=KEY, **extra):
    with google.client() as client:
        return tool.run(client, TOKEN, ME, validate(tool, input), key, **extra)


def propose(tool, google, input):
    with google.client() as client:
        return tool.propose(client, TOKEN, ME, input)


def batches(google):
    return [r for r in google.seen if r.url.path.endswith(":batchUpdate")]


UPDATE = {"file_id": "p1", "slide": 2, "title": "Goals", "bullets": ["Ship it", "Hire"]}


# ---------------------------------------------------------------- registration


def test_slides_tools_are_registered_with_their_effects_and_risks():
    by_name = {t.name: t for t in tools() if t.provider == "google_slides"}
    assert {n: (t.effect, t.risk) for n, t in by_name.items()} == {
        "google_slides.list_files": ("read", "low"),
        "google_slides.read": ("read", "low"),
        "google_slides.create": ("write", "low"),
        "google_slides.update_slide": ("write", "consequential"),
        "google_slides.add_slides": ("write", "consequential"),
    }
    for name in ("google_slides.update_slide", "google_slides.add_slides"):
        assert by_name[name].risk_for is not None and by_name[name].propose is not None
    assert all(t.scopes <= {"https://www.googleapis.com/auth/drive.file"} for t in by_name.values())


def test_changed_meta_names_every_changed_slide():
    assert google_slides.changed_meta([3]) == "Slide 3 changed"
    assert google_slides.changed_meta([3, 5]) == "Slides 3 and 5 changed"
    assert google_slides.changed_meta([3, 5, 7]) == "Slides 3, 5 and 7 changed"


# ---------------------------------------------------------------- reads


def test_list_files_shows_only_decks_with_their_state_and_the_folder(files, google, bound):
    listed(files, google, "p1")
    listed(files, google, "p2", origin="created")
    listed(files, google, "p3", account=OTHER)
    listed(files, google, "d1", app="docs")
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")

    result = run(bound("google_slides.list_files"), google, {})

    assert result["folder"] == "Bud files"
    assert [(f["file_id"], f["origin"], f["status"]) for f in result["files"]] == [
        ("p1", "picked", "ready"),
        ("p2", "created", "ready"),
        ("p3", "picked", OTHER_ACCOUNT),
    ]
    assert google.seen == []


def test_read_returns_each_slide_title_and_text(files, google, bound):
    listed(files, google, deck=rich())
    result = run(bound("google_slides.read"), google, {"file_id": "p1"})
    assert result["title"] == "Pitch"
    assert result["slides"] == [
        {"slide": 1, "title": "Pitch", "text": "Q1 plan"},
        {"slide": 2, "title": "Goals",
         "text": "Ship it\nGrow\n[image]\n[table] Owner\n[chart]\n[video]\n[shape]\nSee notes"},
        {"slide": 3, "title": "Risks", "text": "Late"},
    ]  # fmt: skip
    assert "truncated" not in result


def test_read_caps_text_at_20000_characters(files, google, bound):
    deck = pitch()
    deck.slides[2]["elements"][1]["text"] = "x" * 25000
    listed(files, google, deck=deck)
    result = run(bound("google_slides.read"), google, {"file_id": "p1"})
    assert sum(len(s["text"]) + len(s["title"]) for s in result["slides"]) <= CAP_TEXT
    assert result["truncated"] is True


def test_unlisted_and_other_account_files_are_refused_before_google(files, google, bound):
    google.decks["p9"] = pitch()
    listed(files, google, "p3", account=OTHER)
    read = bound("google_slides.read")
    with pytest.raises(Denied, match="^" + re.escape(NOT_LISTED) + "$"):
        run(read, google, {"file_id": "p9"})
    with pytest.raises(Denied, match="^" + re.escape(OTHER_ACCOUNT) + "$"):
        run(read, google, {"file_id": "p3"})
    with pytest.raises(Denied, match="^" + re.escape(NOT_LISTED) + "$"):
        bound("google_slides.update_slide").risk_for(WS, {**UPDATE, "file_id": "p9"})
    with pytest.raises(Denied, match="^" + re.escape(NOT_LISTED) + "$"):
        propose(bound("google_slides.add_slides"), google,
                {"file_id": "p9", "slides": [{"title": "X", "bullets": []}]})  # fmt: skip
    with google.client() as client:
        with pytest.raises(Denied, match="^" + re.escape(NOT_LISTED) + "$"):
            bound("google_slides.update_slide").find(
                client, TOKEN, ME, KEY, {**UPDATE, "file_id": "p9"}
            )
    assert google.seen == []


def test_a_doc_id_is_not_read_as_a_deck(files, google, bound):
    listed(files, google, "d1", app="docs")
    with pytest.raises(Denied, match="not a Google Slides deck"):
        run(bound("google_slides.read"), google, {"file_id": "d1"})


def test_google_404_marks_the_file_unavailable(files, google, bound):
    files.add(WS, "p1", "slides", "Pitch", "picked", ME, "user-1")  # deleted in Google
    with pytest.raises(Denied, match="^" + re.escape(UNAVAILABLE) + "$"):
        run(bound("google_slides.read"), google, {"file_id": "p1"})
    assert files.get(WS, "p1")["available"] == 0


# ---------------------------------------------------------------- create


DECK = {
    "title": "Launch",
    "slides": [
        {"title": "Launch", "bullets": ["Friday"]},
        {"title": "Steps", "bullets": ["Test", "Ship"]},
        {"title": "Done", "bullets": []},
    ],
}


def test_create_needs_a_bud_folder(files, google, bound):
    with pytest.raises(Denied, match=r"^Pick a folder for Bud files first\.$"):
        run(bound("google_slides.create"), google, DECK)
    assert google.seen == []


def test_create_makes_the_deck_in_the_folder_title_slide_first(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_slides.create")

    result = run(create, google, DECK)

    deck = google.decks["new-1"]
    assert deck.parents == ["folder-1"] and deck.props["aedrova_create"] == KEY
    assert deck.lines() == [("Launch", ["Friday"]), ("Steps", ["Test", "Ship"]), ("Done", [])]
    kinds = [[e["placeholder"] for e in s["elements"]] for s in deck.slides]
    assert kinds == [["CENTERED_TITLE", "SUBTITLE"], ["TITLE", "BODY"], ["TITLE", "BODY"]]
    assert deck.slides[1]["elements"][1]["bullets"] is True
    assert deck.slides[0]["elements"][1]["bullets"] is False
    assert "p" not in deck.ids()  # Drive's empty first slide is gone
    [(_, requests)] = google.writes
    assert json.loads(batches(google)[0].content)["writeControl"] == {"requiredRevisionId": "rev-1"}
    assert requests
    row = files.get(WS, "new-1")
    assert (row["origin"], row["app"], row["title"]) == ("created", "slides", "Launch")
    assert result["file_id"] == "new-1" and result["key"] == KEY
    assert result["card"] == {
        "app": "slides",
        "file_id": "new-1",
        "title": "Launch",
        "url": "https://docs.google.com/presentation/d/new-1/edit",
        "meta": "3 slides",
        "kind": "new",
        "slides": 3,
    }
    with google.client() as client:
        assert create.verify(client, TOKEN, ME, result) is True


def test_create_with_one_slide_says_one_slide(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    result = run(bound("google_slides.create"), google,
                 {"title": "Solo", "slides": [{"title": "Solo", "bullets": []}]})  # fmt: skip
    assert result["card"]["meta"] == "1 slide" and result["card"]["slides"] == 1


def test_create_takes_1_to_30_slides(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_slides.create")
    with pytest.raises(Denied):
        run(create, google, {"title": "None", "slides": []})
    with pytest.raises(Denied):
        run(create, google, {"title": "Many", "slides": [{"title": "x", "bullets": []}] * 31})
    assert google.created == 0


def test_create_retry_after_a_crash_does_not_make_a_second_deck(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_slides.create")
    first = run(create, google, DECK)

    with google.client() as client:
        assert create.find(client, TOKEN, ME, KEY, DECK)["file_id"] == first["file_id"]
        assert create.find(client, TOKEN, ME, "task-9:1", DECK) is None
    again = run(create, google, DECK)

    assert again["file_id"] == first["file_id"] and google.created == 1
    assert len(google.writes) == 1


def test_create_finishes_a_deck_made_before_a_crash(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    google.decks["new-0"] = FakeDeck("Launch", props={"aedrova_create": KEY})
    create = bound("google_slides.create")
    with google.client() as client:
        assert create.find(client, TOKEN, ME, KEY, DECK) is None

    result = run(create, google, DECK)

    assert result["file_id"] == "new-0" and google.created == 0
    assert google.decks["new-0"].lines()[0] == ("Launch", ["Friday"])


def test_create_never_fills_or_deletes_in_a_deck_someone_changed(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    deck = FakeDeck("Launch", props={"aedrova_create": KEY})  # made, then the worker stopped
    deck.slides.append({"id": "own", "elements": [shape("own_t", "Mine", "TITLE")]})
    google.decks["new-0"] = deck
    create = bound("google_slides.create")

    with pytest.raises(Denied, match="Bud left it as it is"):
        run(create, google, DECK)
    with google.client() as client:
        assert create.find(client, TOKEN, ME, KEY, DECK) is None
        assert create.verify(client, TOKEN, ME, {"file_id": "new-0", "key": KEY}) is False

    assert google.writes == [] and [s["id"] for s in deck.slides] == ["p", "own"]
    assert "aedrova_edit" not in deck.props


def test_a_filled_deck_of_blank_slides_is_found_by_its_slide_ids(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_slides.create")
    blank = {"title": "Blank", "slides": [{"title": "", "bullets": []}] * 2}
    crash_after_write(google, create, blank)
    with google.client() as client:
        found = create.find(client, TOKEN, ME, KEY, blank)
    assert found["file_id"] == "new-1" and google.decks["new-1"].props["aedrova_edit"] == KEY
    run(create, google, blank)
    assert len(google.writes) == 1


def crash_after_write(google, tool, input):
    """Run once with the done-marker PATCH failing, as if the worker died after the write."""
    google.drop_done = KEY
    with pytest.raises(Denied):
        run(tool, google, input)
    assert google.drop_done is None


def test_create_retry_after_a_lost_marker_fills_the_deck_once(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_slides.create")
    crash_after_write(google, create, DECK)

    again = run(create, google, DECK)

    assert again["file_id"] == "new-1" and google.created == 1 and len(google.writes) == 1
    assert len(google.decks["new-1"].slides) == 3
    assert google.decks["new-1"].props["aedrova_edit"] == KEY


def test_create_find_after_a_lost_marker_marks_the_filled_deck(files, google, bound):
    files.set_folder(WS, "folder-1", "Bud files", ME, "user-1")
    create = bound("google_slides.create")
    crash_after_write(google, create, DECK)
    with google.client() as client:
        found = create.find(client, TOKEN, ME, KEY, DECK)
        assert found["file_id"] == "new-1" and found["card"]["slides"] == 3
        assert create.verify(client, TOKEN, ME, {"file_id": "new-1", "key": KEY}) is True


# ---------------------------------------------------------------- risk and proposals


def test_edits_to_picked_files_are_consequential_and_created_files_low(files, google, bound):
    listed(files, google, "p1", origin="picked")
    listed(files, google, "p2", origin="created")
    for name in ("google_slides.update_slide", "google_slides.add_slides"):
        tool = bound(name)
        assert tool.risk_for(WS, {**UPDATE, "file_id": "p1"}) == "consequential"
        assert tool.risk_for(WS, {**UPDATE, "file_id": "p2"}) == "low"


def test_propose_update_shows_the_slide_change_and_nothing_else(files, google, bound):
    listed(files, google)
    made, guard = propose(bound("google_slides.update_slide"), google, UPDATE)

    assert made == {
        "app": "slides",
        "file_id": "p1",
        "title": "Pitch",
        "url": "https://docs.google.com/presentation/d/p1/edit",
        "meta": "Slide 2 changed",
        "kind": "proposed",
        "slides": 3,
        "changed": [2],
        "slide": {
            "title": "Goals",
            "bullets": [
                {"text": "Ship it", "mark": "same"},
                {"text": "Grow", "mark": "removed"},
                {"text": "Hire", "mark": "added"},
            ],
        },
    }
    assert "Late" not in json.dumps(made) and "Q1 plan" not in json.dumps(made)
    assert re.fullmatch(r"[0-9a-f]{64}", guard)
    assert google.writes == []


def test_propose_update_shows_a_title_change(files, google, bound):
    listed(files, google)
    made, _ = propose(bound("google_slides.update_slide"), google,
                      {**UPDATE, "title": "Aims", "bullets": ["Ship it", "Grow"]})  # fmt: skip
    assert made["slide"] == {
        "title": "Aims",
        "bullets": [
            {"text": "Goals", "mark": "removed"},
            {"text": "Aims", "mark": "added"},
            {"text": "Ship it", "mark": "same"},
            {"text": "Grow", "mark": "same"},
        ],
    }


def test_update_changes_only_title_and_body_and_the_card_shows_only_them(files, google, bound):
    listed(files, google, origin="created", deck=rich())
    tool = bound("google_slides.update_slide")
    made, _ = propose(tool, google, UPDATE)
    assert made["slide"]["bullets"] == [
        {"text": "Ship it", "mark": "same"},
        {"text": "Grow", "mark": "removed"},
        {"text": "Hire", "mark": "added"},
    ]

    run(tool, google, UPDATE)

    [(_, requests)] = google.writes
    assert not [r for r in requests if "deleteObject" in r]
    assert {next(iter(r.values()))["objectId"] for r in requests} == {"s2b"}
    deck = google.decks["p1"]
    assert [e["id"] for e in deck.slides[1]["elements"]] == [
        "s2t", "s2b", "img1", "tbl1", "ch1", "vid1", "box1", "note1", "num1",
    ]  # fmt: skip
    assert deck.find("note1")["text"] == "See notes"
    assert deck.lines()[1] == ("Goals", ["Ship it", "Hire"])


def test_propose_add_slides_shows_the_new_slides(files, google, bound):
    listed(files, google)
    input = {"file_id": "p1", "slides": [{"title": "Next", "bullets": ["Go"]},
                                         {"title": "Then", "bullets": ["Rest"]}]}  # fmt: skip
    made, guard = propose(bound("google_slides.add_slides"), google, input)
    assert made["kind"] == "proposed" and made["meta"] == "Slides 4 and 5 changed"
    assert (made["slides"], made["changed"]) == (5, [4, 5])
    assert made["slide"] == {
        "title": "Next",
        "bullets": [
            {"text": "Go", "mark": "added"},
            {"text": "Then", "mark": "added"},
            {"text": "Rest", "mark": "added"},
        ],
    }
    assert "Late" not in json.dumps(made)
    assert re.fullmatch(r"[0-9a-f]{64}", guard)


def test_a_21000_character_change_is_refused(files, google, bound):
    listed(files, google)
    message = "That change is too long to approve at once. Split it into smaller edits."
    with pytest.raises(Denied, match="^" + re.escape(message) + "$"):
        propose(bound("google_slides.update_slide"), google,
                {**UPDATE, "bullets": ["y" * 500] * 42})  # fmt: skip
    with pytest.raises(Denied, match="^" + re.escape(message) + "$"):
        long = [{"title": "T", "bullets": ["y" * 500] * 6}] * 7
        propose(bound("google_slides.add_slides"), google, {"file_id": "p1", "slides": long})


# ---------------------------------------------------------------- edits


def test_update_slide_with_its_guard_rewrites_the_slide_marks_and_verifies(files, google, bound):
    listed(files, google, deck=rich())
    tool = bound("google_slides.update_slide")
    input = {**UPDATE, "title": "Aims"}
    _, guard = propose(tool, google, input)

    result = run(tool, google, input, guard=guard)

    deck = google.decks["p1"]
    assert deck.lines() == [("Pitch", ["Q1 plan"]), ("Aims", ["Ship it", "Hire"]),
                            ("Risks", ["Late"])]  # fmt: skip
    assert len(deck.slides[1]["elements"]) == 9  # everything else stays
    assert deck.slides[1]["elements"][1]["bullets"] is True
    assert deck.props["aedrova_edit"] == KEY
    assert json.loads(batches(google)[0].content)["writeControl"] == {"requiredRevisionId": "rev-1"}
    assert result["card"] == {
        "app": "slides",
        "file_id": "p1",
        "title": "Pitch",
        "url": "https://docs.google.com/presentation/d/p1/edit",
        "meta": "Slide 2 changed",
        "kind": "edited",
        "slides": 3,
        "changed": [2],
    }
    with google.client() as client:
        assert tool.verify(client, TOKEN, ME, result) is True
        assert tool.find(client, TOKEN, ME, KEY, input)["file_id"] == "p1"


def body_update(files, google, bound, body, bullets, links=()):
    """Update slide 2's body from ``body`` lines to ``bullets``; the write's requests."""
    deck = pitch()
    deck.slides[1]["elements"][1] = shape("s2b", "\n".join(body), "BODY", bullets=True,
                                          links=links)  # fmt: skip
    listed(files, google, deck=deck)
    tool = bound("google_slides.update_slide")
    input = {**UPDATE, "bullets": bullets}
    _, guard = propose(tool, google, input)
    run(tool, google, input, guard=guard)
    assert deck.lines()[1] == ("Goals", bullets)  # exactly the approved text
    with google.client() as client:
        assert tool.find(client, TOKEN, ME, KEY, input)["file_id"] == "p1"
    [(_, requests)] = google.writes
    assert {"deleteText": {"objectId": "s2b", "textRange": {"type": "ALL"}}} not in requests
    return deck.find("s2b"), requests


def test_update_changing_the_middle_bullet_keeps_the_first_and_last(files, google, bound):
    body = ["First", "Middle", "Last"]
    el, requests = body_update(files, google, bound, body, ["First", "Centre", "Last"],
                               links=["First", "Last"])  # fmt: skip
    assert linked(el) == ["First", "Last"]
    deletes = [r["deleteText"]["textRange"] for r in requests if "deleteText" in r]
    assert deletes == [{"type": "FIXED_RANGE", "startIndex": 6, "endIndex": 13}]
    assert el["bullets"] is True


@pytest.mark.parametrize(
    ("bullets", "links"),
    [
        (["First", "Middle", "Last", "More"], ["First", "Middle", "Last"]),  # pure append
        (["First", "Last"], ["First", "Last"]),  # middle deleted
        (["First", "Middle"], ["First", "Middle"]),  # last deleted
        (["Start", "Middle", "End"], ["Middle"]),  # first and last changed
        (["Zero", "First", "Middle", "Last"], ["First", "Middle", "Last"]),
    ],
)
def test_update_rewrites_only_the_changed_bullets(files, google, bound, bullets, links):
    el, _ = body_update(files, google, bound, ["First", "Middle", "Last"], bullets,
                        links=["First", "Middle", "Last"])  # fmt: skip
    assert linked(el) == links


@pytest.mark.parametrize(
    ("body", "bullets", "title"),
    [
        (["p", "x", "p", "q"], ["p", "q", "x"], "Goals"),  # duplicates, title unchanged
        (["p", "x", "p", "q"], ["p", "q", "x"], "Aims"),
        (["a", "b", "c"], ["c", "a", "b"], "Goals"),  # reordered
        (["a", "b", "c"], ["b", "c", "a"], "Goals"),
        (["p", "p", "x", "p"], ["x", "p", "p", "p"], "Goals"),
    ],
)
def test_the_bullets_kept_are_exactly_the_cards_unchanged_lines(
    files, google, bound, body, bullets, title
):
    deck = pitch()
    deck.slides[1]["elements"][1] = shape("s2b", "\n".join(body), "BODY", bullets=True,
                                          links=body)  # fmt: skip
    listed(files, google, deck=deck)
    tool = bound("google_slides.update_slide")
    input = {**UPDATE, "title": title, "bullets": bullets}
    made, guard = propose(tool, google, input)
    same = [m["text"] for m in made["slide"]["bullets"] if m["mark"] == "same"]
    run(tool, google, input, guard=guard)
    assert deck.lines()[1] == (title, bullets)
    assert same and linked(deck.find("s2b")) == same


def test_update_appends_before_trailing_blank_lines(files, google, bound):
    deck = pitch()
    deck.slides[1]["elements"][1] = shape("s2b", "First\nLast\n\n", "BODY", bullets=True,
                                          links=["First", "Last"])  # fmt: skip
    listed(files, google, deck=deck)
    run(bound("google_slides.update_slide"), google,
        {**UPDATE, "bullets": ["First", "Last", "More"]})  # fmt: skip
    el = deck.find("s2b")
    assert el["text"] == "First\nLast\nMore\n\n" and linked(el) == ["First", "Last"]


def test_update_with_every_bullet_changed_rewrites_the_body(files, google, bound):
    deck = pitch()
    listed(files, google, deck=deck)
    run(bound("google_slides.update_slide"), google, {**UPDATE, "bullets": ["A", "B"]})
    [(_, requests)] = google.writes
    assert {"deleteText": {"objectId": "s2b", "textRange": {"type": "ALL"}}} in requests
    assert deck.lines()[1] == ("Goals", ["A", "B"])


def test_update_counts_utf16_units_around_unchanged_bullets(files, google, bound):
    body = ["🚀 First é", "Middle 👍🏽", "Last 🎉"]
    el, _ = body_update(files, google, bound, body, ["🚀 First é", "Centre 🧪", "Last 🎉", "👋"],
                        links=["🚀 First é", "Last 🎉"])  # fmt: skip
    assert linked(el) == ["🚀 First é", "Last 🎉"]


def test_update_the_title_slide_writes_the_subtitle_without_bullets(files, google, bound):
    listed(files, google, origin="created")
    run(bound("google_slides.update_slide"), google,
        {"file_id": "p1", "slide": 1, "title": "Pitch v2", "bullets": ["Q2 plan"]})  # fmt: skip
    deck = google.decks["p1"]
    assert deck.lines()[0] == ("Pitch v2", ["Q2 plan"])
    assert deck.slides[0]["elements"][1]["bullets"] is False


def test_update_fills_empty_placeholders(files, google, bound):
    deck = pitch()
    deck.slides[2]["elements"] = [shape("s3t", "", "TITLE"), shape("s3b", "", "BODY")]
    listed(files, google, origin="created", deck=deck)
    run(bound("google_slides.update_slide"), google,
        {"file_id": "p1", "slide": 3, "title": "Risks", "bullets": ["Late"]})  # fmt: skip
    assert google.decks["p1"].lines()[2] == ("Risks", ["Late"])


def test_a_slide_out_of_range_is_refused_and_stale_after_a_card(files, google, bound):
    listed(files, google)
    tool = bound("google_slides.update_slide")
    with pytest.raises(Denied, match="isn't in the deck"):
        propose(tool, google, {**UPDATE, "slide": 4})
    _, guard = propose(tool, google, {**UPDATE, "slide": 3})
    del google.decks["p1"].slides[2]  # someone deleted the slide after the preview
    with pytest.raises(Stale):
        run(tool, google, {**UPDATE, "slide": 3}, guard=guard)
    assert google.writes == []


def test_a_slide_without_placeholders_is_refused(files, google, bound):
    deck = pitch()
    deck.slides.append({"id": "s4", "elements": [thing("img4", "image")]})
    listed(files, google, origin="created", deck=deck)
    with pytest.raises(Denied, match="no title"):
        run(bound("google_slides.update_slide"), google, {**UPDATE, "slide": 4})
    assert google.writes == []


def test_a_stale_guard_writes_nothing(files, google, bound):
    listed(files, google, deck=rich())
    tool = bound("google_slides.update_slide")
    _, guard = propose(tool, google, UPDATE)
    deck = google.decks["p1"]
    deck.find("s3b")["text"] = "Later"  # another slide: still fine
    deck.find("img1")["x"] = 500  # moved, not changed: still fine
    run(tool, google, UPDATE, guard=guard, key="task-1:4")
    assert len(google.writes) == 1

    input = {**UPDATE, "bullets": ["Newer"]}
    _, guard = propose(tool, google, input)
    deck.find("s2b")["text"] = "Ship it now\nHire"  # someone edited slide 2 after the preview
    with pytest.raises(Stale):
        run(tool, google, input, guard=guard, key="task-1:5")
    assert len(google.writes) == 1


def test_an_image_added_after_the_preview_makes_the_write_stale(files, google, bound):
    listed(files, google)
    tool = bound("google_slides.update_slide")
    _, guard = propose(tool, google, UPDATE)
    google.decks["p1"].slides[1]["elements"].append(thing("img9", "image"))
    with pytest.raises(Stale):
        run(tool, google, UPDATE, guard=guard)
    assert google.writes == []


def test_a_slide_inserted_before_the_target_makes_the_write_stale(files, google, bound):
    listed(files, google)
    tool = bound("google_slides.update_slide")
    _, guard = propose(tool, google, UPDATE)
    google.decks["p1"].slides.insert(1, {"id": "s9", "elements": [shape("s9t", "New", "TITLE")]})
    with pytest.raises(Stale):
        run(tool, google, UPDATE, guard=guard)
    assert google.writes == []


def test_add_slides_appends_at_the_end(files, google, bound):
    listed(files, google, origin="created")
    input = {"file_id": "p1", "slides": [{"title": "Next", "bullets": ["Go"]},
                                         {"title": "Then", "bullets": []}]}  # fmt: skip
    result = run(bound("google_slides.add_slides"), google, input)
    deck = google.decks["p1"]
    assert deck.lines()[3:] == [("Next", ["Go"]), ("Then", [])]
    assert [[e["placeholder"] for e in s["elements"]] for s in deck.slides[3:]] == [
        ["TITLE", "BODY"],
        ["TITLE", "BODY"],
    ]
    assert result["card"]["kind"] == "edited"
    assert (result["card"]["slides"], result["card"]["changed"]) == (5, [4, 5])
    assert result["card"]["meta"] == "Slides 4 and 5 changed"
    assert "slide" not in result["card"]


def test_add_slides_with_a_stale_guard_writes_nothing(files, google, bound):
    listed(files, google)
    tool = bound("google_slides.add_slides")
    input = {"file_id": "p1", "slides": [{"title": "Next", "bullets": []}]}
    _, guard = propose(tool, google, input)
    del google.decks["p1"].slides[2]  # slide numbers in the card no longer hold
    with pytest.raises(Stale):
        run(tool, google, input, guard=guard)
    assert google.writes == []


def test_retry_after_a_finished_write_does_not_write_twice(files, google, bound):
    listed(files, google, origin="created")
    add = bound("google_slides.add_slides")
    input = {"file_id": "p1", "slides": [{"title": "Next", "bullets": []}]}
    run(add, google, input)
    again = run(add, google, input)
    assert len(google.writes) == 1 and again["file_id"] == "p1"
    assert len(google.decks["p1"].slides) == 4


# ---------------------------------------------------------------- crash, refusal, unclear outcome


@pytest.mark.parametrize("name,input", [
    ("google_slides.add_slides", {"file_id": "p1", "slides": [{"title": "Next", "bullets": []}]}),
    ("google_slides.update_slide", UPDATE),
])  # fmt: skip
def test_retry_after_a_lost_marker_writes_once(files, google, bound, name, input):
    listed(files, google, origin="created")
    tool = bound(name)
    crash_after_write(google, tool, input)
    with google.client() as client:
        assert tool.find(client, TOKEN, ME, KEY, input)["file_id"] == "p1"

    run(tool, google, input)

    assert len(google.writes) == 1
    assert google.decks["p1"].props["aedrova_edit"] == KEY


def test_a_write_that_never_landed_is_made_on_retry(files, google, bound):
    listed(files, google, origin="created")
    add = bound("google_slides.add_slides")
    input = {"file_id": "p1", "slides": [{"title": "Next", "bullets": []}]}
    google.status[":batchUpdate"] = 500
    with pytest.raises(Uncertain):
        run(add, google, input)
    assert google.decks["p1"].props["aedrova_edit"].startswith("pending:")
    del google.status[":batchUpdate"]

    run(add, google, input)

    assert len(google.writes) == 1 and google.decks["p1"].lines()[-1] == ("Next", [])


def human_edit(google, file_id="p1"):
    """Someone types in the deck: its text and revision change, nothing of ours is added."""
    deck = google.decks[file_id]
    deck.find("s1b")["text"] = "Q1 plan, revised"
    deck.revision += 1


@pytest.mark.parametrize("name,input", [
    ("google_slides.add_slides", {"file_id": "p1", "slides": [{"title": "Next", "bullets": []}]}),
    ("google_slides.update_slide", UPDATE),
])  # fmt: skip
def test_a_refused_write_then_a_human_edit_is_never_reported_done(files, google, bound, name,
                                                                  input):  # fmt: skip
    listed(files, google, origin="created")
    tool = bound(name)
    google.status[":batchUpdate"] = 400
    with pytest.raises(Denied) as refused:
        run(tool, google, input)
    assert not isinstance(refused.value, Uncertain)
    del google.status[":batchUpdate"]
    assert "aedrova_edit" not in google.decks["p1"].props
    human_edit(google)

    with google.client() as client:
        with pytest.raises(Uncertain):  # resuming cannot prove it was not made
            tool.find(client, TOKEN, ME, KEY, input)
        assert tool.verify(client, TOKEN, ME, {"file_id": "p1", "key": KEY}) is False
    assert google.writes == []


@pytest.mark.parametrize("name,input", [
    ("google_slides.add_slides", {"file_id": "p1", "slides": [{"title": "Next", "bullets": []}]}),
    ("google_slides.update_slide", UPDATE),
])  # fmt: skip
def test_an_unclear_write_with_our_change_absent_is_not_counted(files, google, bound, name,
                                                                 input):  # fmt: skip
    listed(files, google, origin="created")
    tool = bound(name)
    google.status[":batchUpdate"] = 500
    with pytest.raises(Uncertain):
        run(tool, google, input)
    del google.status[":batchUpdate"]
    human_edit(google)  # the revision moved, but not because of us

    with google.client() as client:
        with pytest.raises(Uncertain):  # resuming cannot prove it was not made
            tool.find(client, TOKEN, ME, KEY, input)
        assert tool.verify(client, TOKEN, ME, {"file_id": "p1", "key": KEY}) is False
    assert google.writes == []


@pytest.mark.parametrize("name,input", [
    ("google_slides.add_slides", {"file_id": "p1", "slides": [{"title": "Next", "bullets": []}]}),
    ("google_slides.update_slide", UPDATE),
])  # fmt: skip
def test_an_unclear_write_with_our_change_present_is_landed(files, google, bound, name, input):
    listed(files, google, origin="created")
    tool = bound(name)
    google.lose_answer = True
    with pytest.raises(Uncertain):
        run(tool, google, input)
    human_edit(google)  # an edit elsewhere does not hide our change

    with google.client() as client:
        assert tool.find(client, TOKEN, ME, KEY, input)["file_id"] == "p1"
        assert tool.verify(client, TOKEN, ME, {"file_id": "p1", "key": KEY}) is True
    run(tool, google, input)

    assert len(google.writes) == 1


RESUMED = [
    ("google_slides.add_slides", {"file_id": "p1", "slides": [{"title": "Next", "bullets": []}]}),
    ("google_slides.update_slide", UPDATE),
]


def unclear_write(google, tool, input):
    """A write whose answer never came, and that Google did not make: the pending marker
    stays on the unchanged file."""
    google.status[":batchUpdate"] = 500
    with pytest.raises(Uncertain):
        run(tool, google, input)
    del google.status[":batchUpdate"]
    assert google.decks["p1"].props["aedrova_edit"].startswith("pending:")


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
    google.decks["p1"].props["aedrova_edit"] = "task-9:1"  # another write since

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
