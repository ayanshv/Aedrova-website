"""Only the approved query leaves this worker. Context ranks public evidence locally."""

import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor

from . import pages

_browser = threading.Lock()


def render(url, html, ip, robot):
    from playwright.sync_api import sync_playwright

    host, _ = pages.target(url)
    with _browser, sync_playwright() as engine:
        browser = engine.chromium.launch(
            executable_path=os.getenv("BUD_CHROMIUM") or None,
            chromium_sandbox=True,
            env={k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "TMPDIR")},
            proxy={"server": "http://127.0.0.1:1", "bypass": "<-loopback>"},
        )
        try:
            context = browser.new_context(service_workers="block", accept_downloads=False)
            page = context.new_page()
            remaining = 8

            def intercept(route):
                nonlocal remaining
                request = route.request
                if (
                    request.method == "GET"
                    and request.resource_type == "document"
                    and request.url.rstrip("/") == url.rstrip("/")
                    and request.frame == page.main_frame
                ):
                    return route.fulfill(content_type="text/html; charset=UTF-8", body=html)
                if request.resource_type == "script" and request.method == "GET" and remaining > 0:
                    remaining -= 1
                    try:
                        origin, path = pages.target(request.url)
                        if origin == host and (
                            robot is None
                            or (
                                robot.can_fetch(pages.AGENT, request.url)
                                and not robot.crawl_delay(pages.AGENT)
                            )
                        ):
                            status, _, body = pages.get(host, ip, path, {}, script=True)
                            if status == 200:
                                return route.fulfill(
                                    content_type="application/javascript", body=body
                                )
                    except (ValueError, OSError):
                        pass
                route.abort()

            context.route("**/*", intercept)
            context.route_web_socket("**/*", lambda ws: ws.close())
            page.goto(url, timeout=15000, wait_until="domcontentloaded")
            page.wait_for_timeout(900)
            return page.locator("body").inner_text(timeout=2500)[:250000]
        finally:
            browser.close()


def terms(text):
    return set(re.findall(r"[a-z0-9]{2,}", text.lower())) - set(
        "the and you are our for with that this from have your new team startup startups "
        "watch keep only about can out".split()
    )


def score(job, text):
    words = terms(text)
    context = terms(job.get("context") or "")
    if "weekend" in words or "weekends" in words or words.intersection({"saturday", "sunday"}):
        words.add("weekend")
    return 6 * len(words & terms(job["objective"])) + 3 * len(words & context)


def search(client, job):
    query = job["objective"]
    response = client.get(
        "https://hn.algolia.com/api/v1/search_by_date",
        params={"query": query, "tags": "story", "hitsPerPage": 30},
    )
    response.raise_for_status()
    candidates = {}
    for item in response.json()["hits"]:
        url = item.get("url") or ""
        try:
            host, _ = pages.target(url)
        except ValueError:
            continue
        title = " ".join((item.get("title") or "").split())[:180]
        if not title:
            continue
        candidates.setdefault(host, (title, url))
    ranked = sorted(candidates.values(), key=lambda pair: score(job, pair[0]), reverse=True)

    def inspect(pair):
        title, url = pair
        try:
            _, lines = pages.read_page(url, {})
        except (OSError, ValueError, pages.http.client.HTTPException):
            return None
        excerpt = max(lines, key=lambda line: score(job, line))[:300]
        return (score(job, title + " " + excerpt), title, url, excerpt)

    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(inspect, ranked[:3]))
    found = sorted((r for r in results if r), reverse=True)
    if results and not found:
        raise ValueError("No pages readable")
    prior = job.get("seen") or []
    entries = {
        pages.digest(url + excerpt): f"{title}\n{url}\n{excerpt}"
        for _, title, url, excerpt in found
    }
    fresh = [value for key, value in entries.items() if key not in prior]
    return dict(
        fingerprint=pages.digest(str(sorted(entries))),
        seen=list(dict.fromkeys([*entries, *prior]))[:120],
        novel=bool(fresh),
        checked=1 + len(found),
        unavailable=len(results) - len(found),
        body="\n\n".join(fresh) or "No matches yet.",
    )
