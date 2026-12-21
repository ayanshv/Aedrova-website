"""The workspace's list of Google files its Buds may use, and its Bud folder."""

import pytest
from cryptography.fernet import Fernet

from aedrova_site.google_files import GoogleFiles
from aedrova_site.store import Denied, Store

WS = "ws-1"
ME = "ana@example.com"


@pytest.fixture
def store(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'gf.db'}", Fernet.generate_key().decode())
    yield store
    store.engine.dispose()


@pytest.fixture
def files(store):
    return GoogleFiles(store)


def test_add_get_and_list_filter_by_app(files):
    row = files.add(WS, "f1", "docs", "Plan", "picked", ME, "user-1")
    assert row["file_id"] == "f1" and row["origin"] == "picked" and row["available"] == 1
    assert row["account"] == ME and row["added_by"] == "user-1" and row["added"] > 0
    files.add(WS, "f2", "sheets", "Budget", "created", ME, "user-1")
    assert files.get(WS, "f1") == row
    assert files.get(WS, "nope") is None
    assert {r["file_id"] for r in files.list(WS)} == {"f1", "f2"}
    assert [r["file_id"] for r in files.list(WS, "sheets")] == ["f2"]
    assert files.list("other") == []


def test_created_is_never_downgraded_to_picked(files):
    files.add(WS, "f1", "docs", "Plan", "created", ME, "user-1")
    row = files.add(WS, "f1", "docs", "Plan v2", "picked", ME, "user-2")
    assert row["origin"] == "created"
    assert row["title"] == "Plan v2"


def test_picked_upgrades_to_created_and_readd_restores_availability(files):
    files.add(WS, "f1", "docs", "Plan", "picked", ME, "user-1")
    files.mark_unavailable(WS, "f1")
    assert files.get(WS, "f1")["available"] == 0
    row = files.add(WS, "f1", "docs", "Plan", "created", ME, "user-1")
    assert row["origin"] == "created" and row["available"] == 1


def test_usable_returns_row(files):
    files.add(WS, "f1", "docs", "Plan", "picked", ME, "user-1")
    assert files.usable(WS, "f1", ME)["file_id"] == "f1"


def test_usable_refuses_unlisted(files):
    with pytest.raises(Denied) as e:
        files.usable(WS, "ghost", ME)
    assert str(e.value) == "That file isn't shared with Aedrova. Add it from Google first."


def test_usable_refuses_other_account_but_keeps_row(files):
    files.add(WS, "f1", "docs", "Plan", "picked", ME, "user-1")
    with pytest.raises(Denied) as e:
        files.usable(WS, "f1", "ben@example.com")
    assert str(e.value) == "Added under another Google account. Reconnect that account to use it."
    assert files.get(WS, "f1") is not None


def test_usable_refuses_unavailable(files):
    files.add(WS, "f1", "docs", "Plan", "picked", ME, "user-1")
    files.mark_unavailable(WS, "f1")
    with pytest.raises(Denied) as e:
        files.usable(WS, "f1", ME)
    assert str(e.value) == "That file is no longer available in Google."


def test_remove_deletes_only_that_row(files):
    files.add(WS, "f1", "docs", "A", "picked", ME, "u")
    files.add(WS, "f2", "docs", "B", "picked", ME, "u")
    files.add("other", "f1", "docs", "A", "picked", ME, "u")
    files.remove(WS, "f1")
    assert files.get(WS, "f1") is None
    assert files.get(WS, "f2") is not None
    assert files.get("other", "f1") is not None


def test_folder_set_replace_and_isolated(files):
    assert files.folder(WS) is None
    files.set_folder(WS, "d1", "Bud files", ME, "user-1")
    row = files.folder(WS)
    assert (row["folder_id"], row["name"], row["account"], row["set_by"]) == (
        "d1", "Bud files", ME, "user-1")
    files.set_folder(WS, "d2", "New", ME, "user-2")
    assert files.folder(WS)["folder_id"] == "d2" and files.folder(WS)["set_by"] == "user-2"
    assert files.folder("other") is None


def test_constructing_twice_keeps_rows(store):
    GoogleFiles(store).add(WS, "f1", "docs", "A", "picked", ME, "u")
    assert GoogleFiles(store).get(WS, "f1") is not None


def test_invalid_app_or_origin_rejected(files):
    with pytest.raises(Exception):  # noqa: B017
        files.add(WS, "f1", "photos", "A", "picked", ME, "u")
    with pytest.raises(Exception):  # noqa: B017
        files.add(WS, "f1", "docs", "A", "uploaded", ME, "u")
