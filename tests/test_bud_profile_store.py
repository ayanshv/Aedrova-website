import pytest
from cryptography.fernet import Fernet

from aedrova_site.bud_tasks.profile_store import ProfileStore
from aedrova_site.store import Store


@pytest.fixture
def profiles(tmp_path):
    store = Store(f"sqlite:///{tmp_path / 'profiles.db'}", Fernet.generate_key().decode())
    return ProfileStore(store)


def test_defaults_and_workspace_isolation(profiles):
    initial = profiles.get("w", "d")
    assert initial["style"] == "ask_consequential" and initial["responsibilities"] == ""
    value = profiles.put("w", "d", "owner", "Track reviews", "ask_writes")
    assert ProfileStore(profiles.store).get("w", "d") == value
    assert value["style"] == "ask_writes" and value["responsibilities"] == "Track reviews"
    assert profiles.get("other", "d")["responsibilities"] == ""
    assert profiles.get("w", "other")["style"] == "ask_consequential"
    profiles.put("w", "d", "admin", "x" * 600, "ask_consequential")
    assert profiles.get("w", "d")["responsibilities"] == "x" * 600


@pytest.mark.parametrize(
    "value,style",
    [
        ("x" * 601, "ask_writes"),
        ("ok", "automatic"),
        (None, "ask_writes"),
        ("bad\x00text", "ask_writes"),
        ("ok", []),
    ],
)
def test_rejects_invalid_profile(profiles, value, style):
    with pytest.raises(ValueError):
        profiles.put("w", "d", "owner", value, style)
    assert profiles.get("w", "d")["responsibilities"] == ""


def test_refuses_credentials_before_writing(profiles, monkeypatch):
    monkeypatch.setattr(
        "aedrova_site.bud_tasks.profile_store.credential_rules",
        lambda data: ["match"] if data == b"private" else [],
    )
    with pytest.raises(ValueError) as error:
        profiles.put("w", "d", "owner", "private", "ask_writes")
    assert "private" not in str(error.value)
    assert profiles.get("w", "d")["style"] == "ask_consequential"
