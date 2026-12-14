"""Check genuine capture inventory and owner-confirmed public team details."""

import hashlib
import json
import struct
from pathlib import Path

from test_public_pages import client  # noqa: F401

from aedrova_site.team import TEAM_MEMBERS

STATIC = Path(__file__).parents[1] / "aedrova_site/static"


def test_team_is_server_rendered_on_dedicated_page(client):  # noqa: F811
    for path in ("/team",):
        response = client.get(path)
        assert response.status_code == 200
        markup = response.text.split("<main", 1)[1]
        assert 'id="meet-the-team"' in markup
        for person in TEAM_MEMBERS:
            assert person["name"] in markup
            assert person["role"].replace("&", "&amp;") in markup
            assert person["bio"] in markup
        assert markup.count('class="team-member"') == 3
        for slug, alias in (("ayansh-varma", "ayanshv"), ("abhinav-thirumala", "abhinavt")):
            card = markup.split(f'id="{slug}"', 1)[1].split("</article>", 1)[0]
            email = f"{alias}@aedrova.com"
            assert f'href="mailto:{email}">{email}</a>' in card
        assert markup.count('class="team-photo"') == 3
        assert TEAM_MEMBERS[0]["role"] == "Co-Founder & CEO / CTO"
        for person in TEAM_MEMBERS[:3]:
            assert f'src="{person["photo"]}"' in markup
            assert f'alt="{person["name"]},' in markup
            image = client.get(person["photo"])
            assert image.status_code == 200
            assert image.content.startswith(b"\xff\xd8")
            assert b"Exif\x00\x00" not in image.content

        founders = markup.index('id="team-tier-founders"')
        for person in TEAM_MEMBERS:
            assert founders < markup.index(person["name"])
        assert "Bio coming soon" not in markup
        assert 'href="/team"' in markup
        assert "/static/team/ayansh-varma.jpg" in markup
    for path in ("/", "/about"):
        markup = client.get(path).text
        assert 'href="/team"' in markup
        assert 'class="team-member"' not in markup


def test_capture_inventory_and_home_screenshot(client):  # noqa: F811
    inventory = json.loads((STATIC / "product-captures.json").read_text())
    assert inventory["captured_at"] == "2026-10-26"
    captures = {item["file"]: item for item in inventory["captures"]}
    assert len(captures) == 24
    for name, item in captures.items():
        data = (STATIC / name).read_bytes()
        assert hashlib.sha256(data).hexdigest() == item["sha256"]
        assert struct.unpack(">II", data[16:24]) == (item["width"], item["height"])
    # The home page shows one current app screenshot; the older phone-only preview is gone.
    markup = client.get("/").text
    assert "workspace-preview" not in markup and "workspace-peek" not in markup
    assert "/static/shot-thread-light.webp" in markup
