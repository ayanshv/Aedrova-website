import socket
import threading

import httpx
import pytest

from aedrova_site.bud_tasks import pages, personal


@pytest.mark.parametrize(
    "url",
    [
        "https://127.0.0.1",
        "https://example.com:8443",
        "http://example.com",
        "https://secret@example.com",
        "https://example.com/?token=x",
        "https://test.local",
    ],
)
def test_target(url):
    with pytest.raises(ValueError):
        pages.target(url)


def test_mixed_dns(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args: [(0, 0, 0, 0, (ip, 443)) for ip in ("8.8.8.8", "169.254.169.254")],
    )
    with pytest.raises(ValueError):
        pages.address("public.example")


def test_page(monkeypatch):
    monkeypatch.setattr(pages, "address", lambda _: "8.8.8.8")
    monkeypatch.setattr(pages, "_hosts", {})
    replies = [
        (200, {}, "User-agent: *\nDisallow: /"),
        (404, {}, ""),
        (302, {}, ""),
        (404, {}, ""),
        (
            200,
            {"ETag": "abc"},
            "<script>hidden</script><p>Monthly pricing now includes unlimited team plans</p>",
        ),
        (404, {}, ""),
        (304, {}, ""),
    ]

    def get(host, ip, path, headers):
        if len(replies) == 1:
            assert headers["If-None-Match"] == "abc"
        return replies.pop(0)

    monkeypatch.setattr(pages, "get", get)
    job = dict(source="Public page", objective="https://example.com/plans")
    for _ in range(2):
        with pytest.raises(ValueError):
            pages.watch(job)
        pages._hosts.clear()
    first = pages.watch(job)
    assert first["novel"] and "hidden" not in first["body"]
    pages._hosts.clear()
    assert not pages.watch(dict(job, page_state=first["page_state"]))["novel"]
    assert not replies


def test_cache_and_independent_history(monkeypatch):
    calls = []
    monkeypatch.setattr(pages, "_cache", {})

    def read(url, prior):
        calls.append(url)
        if url == pages.DIRECTORY[1]:
            raise ValueError()
        return {"digest": "test"}, ["New accelerator deadline"]

    monkeypatch.setattr(pages, "read_page", read)
    job = dict(source="Startup opportunities", objective="startup")
    first = pages.watch(job)
    assert first["checked"] == 2 and first["unavailable"] == 1
    assert not pages.watch(dict(job, page_state=first["page_state"]))["novel"]
    assert pages.watch(job)["novel"] and calls.count(pages.DIRECTORY[0]) == 1


def test_concurrency(monkeypatch):
    scheduler = personal.PersonalScheduler(None)
    stop = threading.Event()
    barrier = threading.Barrier(4, action=stop.set, timeout=3)
    jobs = []

    def exchange(lease):
        jobs.append(lease)
        return {"source": "Hacker News"}

    monkeypatch.setattr(scheduler, "exchange", exchange)
    monkeypatch.setattr(scheduler, "run", lambda *_: barrier.wait())
    scheduler.serve(stop)
    assert len(set(jobs)) == 4 and not barrier.broken


def test_partial_index_failure(monkeypatch):
    def discover(client, source, topic):
        if source == "Open source":
            raise httpx.RequestError("unavailable")
        return [("id", "New item", "today", "https://example.com")]

    monkeypatch.setattr(personal, "discover", discover)
    job = dict(source="Cross-source", objective="startup")
    first = personal.read_source(None, job)
    assert first["checked"] == 2 and first["unavailable"] == 1
    assert not personal.read_source(None, dict(job, seen=first["seen"]))["novel"]


def test_discovery_keeps_context_private(monkeypatch):
    from aedrova_site.bud_tasks.discovery import search

    def respond(request):
        assert request.url.params["query"] == "robotics" and "health" not in str(request.url)
        return httpx.Response(
            200,
            json={
                "hits": [
                    {"title": "robotics " + name, "url": "https://" + name + ".org/"}
                    for name in ["industrial", "health"]
                ]
            },
        )

    monkeypatch.setattr(pages, "read_page", lambda url, old: ({}, ["robotics"]))
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        job = dict(objective="robotics", context="health")
        result = search(client, job)
        assert result["body"].startswith("robotics health")
        assert not search(client, dict(job, seen=result["seen"]))["novel"]


def test_public_web_without_hn(monkeypatch):
    from aedrova_site.bud_tasks.discovery import search

    hosts = set()

    def respond(request):
        assert "clinical" not in str(request.url)
        hosts.add(request.url.host)
        if request.url.host == "dev.to":
            return httpx.Response(
                200, json=[{"title": "Robotics", "url": "https://dev.to/robotics"}]
            )
        return httpx.Response(503)

    monkeypatch.setattr(
        pages, "read_page", lambda url, old: ({}, ["New robotic arms support clinical research."])
    )
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        job = dict(objective="robotics", context="clinical", source="Public web")
        result = search(client, job)
        assert "dev.to/robotics" in result["body"] and len(hosts) == 6
        assert result["checked"] == 2 and result["unavailable"] == 5
        assert not search(client, dict(job, seen=result["seen"]))["novel"]


def test_local_encoder_distinguishes_markets():
    import os

    from aedrova_site.bud_tasks.meaning import similarities

    if not os.getenv("BUD_ENCODER"):
        pytest.skip("Run scripts/install_encoder.py first")
    a, b = "Autonomous machines pick and pack orders", "A surgical assistant for hospitals"
    for context, preferred, other in [
        ("warehouse logistics distribution centers", a, b),
        ("medical device for operating rooms", b, a),
    ]:
        scores = similarities(dict(objective="robotics", context=context), [a, b])
        assert scores[preferred] > scores[other]


def test_excerpt_display():
    from aedrova_site.bud_tasks.discovery import finding, useful

    assert not useful("# robotics # ai # programming # machinelearning", "Example")
    report = finding(
        "# Example [redirect](file:///bad)", "https://example.org", "DEV", "### Heading"
    )
    assert report.count("](") == 1 and "###" not in report and "https://example.org" in report


def test_public_discovery_follows_relevant_external_links(monkeypatch):
    from aedrova_site.bud_tasks import discovery

    monkeypatch.setattr(discovery, "discover_web", lambda *_: [])
    seed = "https://independent.example/news"
    article = "https://newsite.example/report"
    monkeypatch.setattr(discovery, "index", lambda *_: [("Robotics events", seed)])
    monkeypatch.setattr(discovery, "similarities", lambda *_: {})
    monkeypatch.setattr(pages, "_hosts", {})
    monkeypatch.setattr(pages, "address", lambda _: "8.8.8.8")
    reads = []

    def get(host, ip, path, headers):
        if path == "/robots.txt":
            return 404, {}, ""
        reads.append(host)
        return (
            200,
            {},
            (
                "<p>Robotics research and events for industrial warehouse automation.</p>"
                f'<a href="{article}">Robotics <b>events</b></a>'
                '<a href="https://host.internal/">Robotics</a>'
                '<a href="https://other.example/" rel="nofollow">Robotics</a>'
                '<a href="https://ignored.example/">About</a>'
            ),
        )

    monkeypatch.setattr(pages, "get", get)
    result = discovery.search(None, dict(source="Public web", objective="robotics"))
    assert article in result["body"]
    assert reads == ["independent.example", "newsite.example"]


@pytest.mark.parametrize("apostrophe", ["'", "’"])
def test_omit_site_action_errors(apostrophe):
    from aedrova_site.bud_tasks.discovery import useful

    assert not useful(f"You can{apostrophe}t perform that action at this time.", "Robotics")


def test_general_search_can_discover_unlisted_domain_without_vertical_indexes(monkeypatch):
    from aedrova_site.bud_tasks.discovery import search

    def respond(request):
        assert request.url.host == "html.duckduckgo.com"
        assert dict(request.url.params) == {"q": "robotics"}
        return httpx.Response(
            200,
            text=(
                '<a class="result__a" href="//duckduckgo.com/l/?uddg='
                'https%3A%2F%2Fstudio.example%2Ffund">'
                "Robotics <b>fund</b></a>"
                '<a class="result__a" href="https://private.internal/">Robotics</a>'
            ),
        )

    def read(url, previous):
        assert url == "https://studio.example/fund"
        return {}, ["Robotics accelerator applications are open this weekend."]

    monkeypatch.setattr(pages, "read_page", read)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        result = search(client, dict(source="Public web", objective="robotics", context="private"))
    assert "studio.example/fund" in result["body"]
    assert result["checked"] == 2 and not result["unavailable"]


def test_saved_destinations_are_rechecked_when_search_is_down(monkeypatch):
    from aedrova_site.bud_tasks import discovery

    def unavailable(*args):
        raise ValueError("Search offline")

    reads = []

    def read(url, old):
        reads.append(url)
        return {}, ["Robotics applications open for warehouse startups on Friday."]

    monkeypatch.setattr(discovery, "discover_web", unavailable)
    monkeypatch.setattr(pages, "read_page", read)
    url = "https://unlisted.example/apply"
    job = dict(
        source="Public web",
        objective="robotics",
        page_state={
            "destinations": [
                ["Robotics", url],
                ["private", "https://a.internal/"],
                None,
                [4, False],
            ]
        },
    )
    result = discovery.search(None, job)
    assert reads == [url]
    assert result["page_state"]["discovery"] == "saved"
    assert "Friday" in result["body"] and result["unavailable"] == 1
    assert not discovery.search(None, dict(job, seen=result["seen"]))["novel"]
    assert reads == [url, url]


def test_followups_skip_roundups_but_keep_application_evidence():
    from aedrova_site.bud_tasks.search_reply import research_reply

    def followup(detail):
        return research_reply(
            "accelerators",
            [("Top accelerators", "https://list.example/", detail)],
            watch=True,
            followup=True,
        )

    assert not followup("Another top 10 list")
    assert "apply by Friday" in followup("Teams should apply by Friday.")
