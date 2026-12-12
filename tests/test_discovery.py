import csv
import hashlib
import json
from html.parser import HTMLParser
from urllib.robotparser import RobotFileParser
from xml.etree import ElementTree

import pytest
from fastapi.testclient import TestClient

from aedrova_site.app import create_app
from aedrova_site.config import Config
from aedrova_site.discovery import robots
from scripts.export_waitlist import export


@pytest.fixture
def public_client(tmp_path):
    app = create_app(
        Config(
            origin="https://aedrova.com",
            database=f"sqlite:///{tmp_path / 'discovery.db'}",
            waitlist_only=True,
        )
    )
    with TestClient(app) as client:
        yield client
    app.state.store.engine.dispose()


class Schema(HTMLParser):
    def __init__(self, markup):
        super().__init__()
        self.reading = False
        self.parts = []
        self.feed(markup)

    def handle_starttag(self, tag, attrs):
        if tag == "script" and dict(attrs).get("type") == "application/ld+json":
            self.reading = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.reading = False

    def handle_data(self, text):
        if self.reading:
            self.parts.append(text)


def test_public_crawl_rules_allow_discovery_not_private_routes(public_client):
    response = public_client.get("/robots.txt")
    assert "x-robots-tag" not in response.headers
    assert "x-robots-tag" not in public_client.get("/sitemap.xml").headers
    parser = RobotFileParser()
    parser.parse(response.text.splitlines())
    for agent in [
        "Googlebot",
        "bingbot",
        "OAI-SearchBot",
        "Claude-SearchBot",
        "ChatGPT-User",
        "Claude-User",
        "Google-Extended",
        "GPTBot",
        "ClaudeBot",
        "PerplexityBot",
    ]:
        assert parser.can_fetch(agent, "https://aedrova.com/product")
        for path in [
            "/api/session",
            "/account",
            "/signin",
            "/signup",
            "/auth/callback?code=secret",
            "/dots/authorize/token",
            "/onboarding",
        ]:
            assert not parser.can_fetch(agent, "https://aedrova.com" + path)
    assert parser.site_maps() == ["https://aedrova.com/sitemap.xml"]
    root = ElementTree.fromstring(public_client.get("/sitemap.xml").text)
    urls = [element.text for element in root.findall("{*}url/{*}loc")]
    assert "https://aedrova.com/product" in urls
    assert all("?" not in url and "onboarding" not in url and "/account" not in url for url in urls)
    for url in urls:
        assert public_client.get(url).status_code == 200


def test_schema_is_factual_and_canonical_has_no_session_query(public_client):
    page = public_client.get("/product?token=never-publish-this")
    graph = json.loads("".join(Schema(page.text).parts))["@graph"]
    assert {item["@type"] for item in graph} == {"Organization", "WebSite", "SoftwareApplication"}
    assert not any(
        "offers" in item or "aggregateRating" in item or "downloadUrl" in item for item in graph
    )
    assert 'href="https://aedrova.com/product"' in page.text
    assert "never-publish-this" not in page.text
    assert 'name="robots" content="index, follow' in page.text
    assert 'href="/onboarding"' in public_client.get("/").text
    assert public_client.get("/onboarding").headers["x-robots-tag"] == "noindex"
    assert public_client.get("/api/session").status_code in {401, 403}


def test_download_landing_can_be_recrawled_without_unlocking_release(public_client):
    parser = RobotFileParser()
    parser.parse(public_client.get("/robots.txt").text.splitlines())
    for agent in ["Googlebot", "OAI-SearchBot", "Claude-SearchBot"]:
        assert parser.can_fetch(agent, "https://aedrova.com/download")
        assert not parser.can_fetch(agent, "https://aedrova.com/download/private.dmg")
        assert not parser.can_fetch(agent, "https://aedrova.com/api/download")
    response = public_client.get("/download", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/waitlist"
    assert response.headers["x-robots-tag"] == "noindex"
    assert public_client.get("/api/download").status_code != 200
    assert "<loc>https://aedrova.com/download</loc>" not in public_client.get("/sitemap.xml").text


def test_staging_and_preview_do_not_advertise_indexing(tmp_path):
    config = Config(
        origin="https://preview.example", database=f"sqlite:///{tmp_path / 'preview.db'}"
    )
    app = create_app(config)
    with TestClient(app) as client:
        assert client.get("/robots.txt").text == "User-agent: *\nDisallow: /\n"
        assert client.get("/product").headers["x-robots-tag"] == "noindex"
        assert "SoftwareApplication" not in client.get("/product").text
        assert not ElementTree.fromstring(client.get("/sitemap.xml").text).findall("{*}url")
    app.state.store.engine.dispose()
    config.origin = "https://aedrova.com"
    config.deployment_environment = "staging"
    assert robots(config) == "User-agent: *\nDisallow: /\n"


def test_referral_is_optional_validated_encrypted_and_exported(public_client, tmp_path):
    headers = {"origin": "https://aedrova.com"}
    payload = {
        "email": "referral@example.com",
        "consent": True,
        "age_confirmed": True,
        "referral_source": "chatgpt",
        "referral_detail": "=danger()",
    }
    assert public_client.post("/api/waitlist", json=payload, headers=headers).status_code == 200
    store = public_client.app.state.store
    token = "waitlist:" + hashlib.sha256(b"referral@example.com").hexdigest()
    assert store.session(token)["referral_source"] == "chatgpt"
    path = tmp_path / "private.csv"
    assert export(store, path) == 1
    with path.open() as file:
        row = list(csv.DictReader(file))[0]
    assert row["referral_source"] == "chatgpt"
    assert row["referral_detail"] == "'=danger()"
    for invalid in [{"referral_source": "unknown"}, {"referral_detail": "a" * 161}]:
        assert (
            public_client.post(
                "/api/waitlist", json={**payload, **invalid}, headers=headers
            ).status_code
            == 422
        )
    assert (
        public_client.post(
            "/api/waitlist", json={**payload, "referral_source": "prefer_not"}, headers=headers
        ).status_code
        == 200
    )
    assert store.session(token)["referral_detail"] == ""
    assert (
        public_client.post(
            "/api/waitlist",
            json={"email": "optional@example.com", "consent": True, "age_confirmed": True},
            headers=headers,
        ).status_code
        == 200
    )
    page = public_client.get("/onboarding").text
    for label in ["ChatGPT", "Claude", "Gemini", "Perplexity", "Prefer not to say"]:
        assert label in page
    assert 'id="wizard-next"' in page
    assert public_client.get("/account", follow_redirects=False).headers["location"] == "/waitlist"


@pytest.mark.parametrize("path", ["/faq", "/about", "/research/crawlability"])
def test_public_reference_pages_are_readable_without_javascript(public_client, path):
    response = public_client.get(path)
    assert response.status_code == 200
    assert "<article" in response.text and "<h1>" in response.text
    assert 'datetime="2026-10-22"' in response.text
    assert f'href="https://aedrova.com{path}"' in response.text
    assert "index, follow" in response.text
    data = json.loads("".join(Schema(response.text).parts))
    if path == "/about":
        data = next(node for node in data["@graph"] if node["@type"] == "AboutPage")
    assert data["author"]["name"] == "Aedrova team"
    assert data["url"] == "https://aedrova.com" + path
    assert "<loc>https://aedrova.com" + path + "</loc>" in public_client.get("/sitemap.xml").text
    assert f'href="{path}"' in public_client.get("/").text


def test_team_and_about_connect_real_people_to_brand(public_client):
    from aedrova_site.team import TEAM_MEMBERS, anchor

    for path in ("/team", "/about"):
        response = public_client.get(path)
        graph = json.loads("".join(Schema(response.text).parts))["@graph"]
        org = next(node for node in graph if node["@type"] == "Organization")
        assert org["name"] == "Aedrova"
        assert "legalName" not in org
        assert org["logo"] == "https://aedrova.com/favicon.png"
        assert [p["name"] for p in org["founder"]] == [
            member["name"] for member in TEAM_MEMBERS[:3]
        ]
        page = next(node for node in graph if node["@type"] == "AboutPage")
        assert page["url"] == "https://aedrova.com" + path
        people = [node for node in graph if node["@type"] == "Person"]
        assert len(people) == 3
        body = response.text.split("<main", 1)[1]
        for person, member in zip(people, TEAM_MEMBERS, strict=True):
            assert person["name"] == member["name"]
            assert person["jobTitle"] == member["role"]
            assert person["worksFor"] == {"@id": org["@id"]}
            assert person["@id"] == "https://aedrova.com/team#" + anchor(member)
            assert member["name"] in body
            if path == "/team":
                assert f'id="{anchor(member)}"' in body
                assert person["description"] == member["bio"]
        assert "aggregateRating" not in json.dumps(graph)
        assert "noindex" not in response.headers.get("x-robots-tag", "")


def test_home_founders_match_visible_team_summary(public_client):
    response = public_client.get("/")
    graph = json.loads("".join(Schema(response.text).parts))["@graph"]
    organization = next(node for node in graph if node["@type"] == "Organization")
    body = response.text.split("<main", 1)[1]
    assert len(organization["founder"]) == 3
    for person in organization["founder"]:
        assert person["name"] in body
    assert 'href="/team"' in body


def test_llms_txt_is_public_and_points_to_public_pages(public_client):
    response = public_client.get("/llms.txt")
    assert response.status_code == 200
    assert "x-robots-tag" not in response.headers
    assert response.text.startswith("# Aedrova")
    assert "https://aedrova.com/product" in response.text
    assert "/account" not in response.text


def test_slack_teams_alternative_page_is_public_honest_and_listed(public_client):
    path = "/alternatives/slack-and-teams"
    response = public_client.get(path)
    assert response.status_code == 200
    assert "index, follow" in response.text
    assert "not affiliated" in response.text
    assert "<loc>https://aedrova.com" + path + "</loc>" in public_client.get("/sitemap.xml").text
    assert path in public_client.get("/llms.txt").text
    assert f'href="{path}"' in public_client.get("/").text
    assert "Slack" in public_client.get("/faq").text


def test_home_page_names_the_site_aedrova_for_search_results(public_client):
    # Google shows the WebSite name above the result's URL.
    graph = json.loads("".join(Schema(public_client.get("/").text).parts))["@graph"]
    website = next(item for item in graph if item["@type"] == "WebSite")
    assert website["name"] == "Aedrova"
    assert website["url"] == "https://aedrova.com/"
    assert website["alternateName"] == ["Aedrova Inc", "aedrova"]
