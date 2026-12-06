from uuid import uuid4

from aedrova_site.bud_tasks import profiles

ROLE_KEYS = ("builder", "designer", "marketing", "finance", "research", "product")


def test_every_role_has_best_for_and_hand_to():
    assert set(profiles.ROLES) == set(ROLE_KEYS)
    for key, role in profiles.ROLES.items():
        assert isinstance(role["best_for"], tuple) and role["best_for"], key
        assert all(isinstance(kind, str) and kind.strip() for kind in role["best_for"]), key
        assert isinstance(role["hand_to"], dict) and role["hand_to"], key
        for kind, target in role["hand_to"].items():
            assert kind.strip(), key
            assert target == "main" or (target in profiles.ROLES and target != key), (key, kind)
            assert kind not in role["best_for"], (key, kind)
    assert profiles.ROLES["finance"]["hand_to"]["build an app or website"] == "main"
    assert profiles.ROLES["finance"]["hand_to"]["market research"] == "research"
    assert profiles.ROLES["marketing"]["hand_to"]["build an app or website"] == "main"
    assert profiles.ROLES["marketing"]["hand_to"]["market research"] == "research"
    assert profiles.ROLES["builder"]["hand_to"]["pricing and revenue analysis"] == "finance"


def test_roster_excludes_self_and_lists_main_agent():
    me, money, odd = str(uuid4()), str(uuid4()), str(uuid4())
    team = [
        {"id": me, "name": "Nav", "role": "builder"},
        {"id": money, "name": "Penny", "role": "Finance · Watch revenue"},
        {"id": odd, "name": "Vibes", "role": "Chief of vibes"},
    ]
    text = profiles.roster_text(team, me)
    lines = text.splitlines()
    finance = profiles.ROLES["finance"]
    assert lines[0] == "Penny (Finance): " + ", ".join(finance["best_for"])
    assert lines[1] == "Vibes (Chief of vibes): " + ", ".join(profiles.GENERIC["best_for"])
    assert lines[-1] == "Aedrova (main agent): builds and changes the project's code"
    assert len(lines) == 3
    assert "Nav" not in text
    assert profiles.roster_text(team, {"id": me}) == text
    assert profiles.roster_text([], me) == (
        "Aedrova (main agent): builds and changes the project's code"
    )
