"""Only the approved query leaves this worker. Context ranks public evidence locally."""

import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor

import httpx

from . import pages
from .meaning import similarities
from .open_search import discover_web
from .search_reply import research_reply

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


def index(client, name, query):
    if name == "GitHub":
        result = client.get(
            "https://api.github.com/search/repositories",
            params={"q": query + " in:name,description", "per_page": 12},
        )
        result.raise_for_status()
        return [
            (row["full_name"] + " " + (row.get("description") or ""), row["html_url"])
            for row in result.json()["items"]
        ]
    if name == "OpenAlex":
        result = client.get(
            "https://api.openalex.org/works",
            params={
                "search": query,
                "per_page": 12,
                "sort": "publication_date:desc",
                "select": "title,primary_location,id",
            },
        )
        result.raise_for_status()
        return [
            (row["title"], (row.get("primary_location") or {}).get("landing_page_url") or row["id"])
            for row in result.json()["results"]
        ]
    if name == "DEV":
        tag = "".join(re.findall("[a-z0-9]", query.lower()))[:32]
        if not tag:
            return []
        result = client.get("https://dev.to/api/articles", params={"tag": tag, "per_page": 10})
        result.raise_for_status()
        return [(row["title"], row["url"]) for row in result.json()]
    if name == "GDELT":
        result = client.get(
            "https://api.gdeltproject.org/api/v2/doc/doc",
            params={
                "query": query,
                "mode": "artlist",
                "format": "json",
                "maxrecords": 20,
                "sort": "datedesc",
            },
        )
        result.raise_for_status()
        return [(row["title"], row["url"]) for row in result.json()["articles"]]
    response = client.get(
        "https://hn.algolia.com/api/v1/search_by_date",
        params={"query": query, "tags": "story", "hitsPerPage": 30},
    )
    response.raise_for_status()
    return [(item.get("title"), item.get("url")) for item in response.json()["hits"]]


def useful(line, title):
    if (
        len(line) < 40
        or line.lstrip().startswith(("#", "http", "GitHub -"))
        or line.count("#") >= 2
    ):
        return False
    if re.search(
        r"can(?:not|[’']t) perform that action|reload to refresh|error while loading|"
        r"sign in|accept cookies|skip to content|privacy policy|subscribe to|all rights reserved",
        line,
        re.I,
    ):
        return False
    return line.casefold() != title.casefold()


def finding(title, url, name, excerpt):
    def plain(value):
        return " ".join(re.sub(r"[<>\[\]#*_~`\\]", " ", value).split())

    label = plain(title) or name
    detail = plain(excerpt)
    if len(detail) > 215:
        detail = detail[:215].rsplit(" ", 1)[0] + "…"
    line = f"[{label}]({url}) · {name}"
    return line if not detail or label == detail else line + "\n\n" + detail


def search(client, job):
    broad = job.get("source") == "Public web"
    indexes = ["Hacker News"]
    if broad:
        indexes += ["GitHub", "OpenAlex", "GDELT", "DEV"]
    missed = 0
    candidates = {}
    general = 0
    refreshed = False
    if broad:
        try:
            for title, url in discover_web(client, job["objective"]):
                try:
                    host, _ = pages.target(url)
                except ValueError:
                    continue
                candidates[url] = (title, url, host)
        except (httpx.HTTPError, ValueError):
            pass
        general = 1
        refreshed = bool(candidates)
        if not refreshed:
            missed += 1
            # Cached titles are hints only. Every destination must pass the normal
            # public-page checks and provide fresh evidence before it can be sent.
            state = job.get("page_state") or {}
            saved = state.get("destinations") if isinstance(state, dict) else None
            if isinstance(saved, list):
                for row in saved[:20]:
                    if not isinstance(row, list) or len(row) != 2:
                        continue
                    title, url = row
                    if not isinstance(title, str) or not isinstance(url, str):
                        continue
                    title = " ".join(title.split())[:180]
                    if not title:
                        continue
                    try:
                        host, _ = pages.target(url)
                    except ValueError:
                        continue
                    candidates[url] = (title, url, host)
        if candidates:
            indexes = []
    with ThreadPoolExecutor(max(1, len(indexes))) as pool:
        jobs = {name: pool.submit(index, client, name, job["objective"]) for name in indexes}
        for name, future in jobs.items():
            try:
                rows = future.result()
            except (httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
                missed += 1
                continue
            for title, url in rows:
                if not isinstance(url, str) or not isinstance(title, str) or not title.strip():
                    continue
                try:
                    pages.target(url)
                except ValueError:
                    continue
                candidates.setdefault(url, (" ".join(title.split())[:180], url, name))
    if not candidates and missed == len(indexes) + general:
        raise ValueError("Search services unavailable")
    choices = list(candidates.values())
    semantic = similarities(job, [r[0] for r in choices])

    def weight(title):
        return score(job, title) + 32 * semantic.get(title, 0)

    ranked = sorted(choices, key=lambda row: weight(row[0]), reverse=True)
    # Sort before collapsing hosts so the first repository cannot hide a better match.
    if broad:
        distinct = {}
        for row in ranked:
            if semantic and semantic[row[0]] < 0.18 and not terms(row[0]) & terms(job["objective"]):
                continue
            distinct.setdefault(pages.target(row[1])[0], row)
        ranked = list(distinct.values())
    # Reserve a page per index before filling remaining slots.
    picks = []
    for row in ranked:
        if row[2] not in {item[2] for item in picks}:
            picks.append(row)
    for row in ranked:
        if row not in picks and row[1] not in {item[1] for item in picks}:
            picks.append(row)

    def inspect(pair):
        title, url, name = pair
        try:
            metadata, lines = pages.read_page(url, {})
        except (OSError, ValueError, pages.http.client.HTTPException):
            return None
        shortlist = sorted(
            (line for line in lines if useful(line, title)),
            key=lambda line: score(job, line),
            reverse=True,
        )[:6] or [title]
        matches = similarities(job, shortlist)
        excerpt = max(shortlist, key=lambda line: score(job, line) + 32 * matches.get(line, 0))
        rank = weight(title) + 32 * matches.get(excerpt, 0)
        return (rank, title, url, excerpt[:300], name), metadata.get("_links", [])

    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(inspect, picks[: 5 if broad else 3]))
        if broad:
            # Follow one hop beyond the search indexes, with the same public page checks.
            visited = {pages.target(row[1])[0] for row in picks[:5]}
            links = {url: label for result in results if result for label, url in result[1]}
            semantic.update(similarities(job, list(links.values())))
            extra = []
            for url, label in sorted(links.items(), key=lambda item: weight(item[1]), reverse=True):
                host = pages.target(url)[0]
                if host in visited or (
                    not terms(label) & terms(job["objective"]) and semantic.get(label, 0) < 0.4
                ):
                    continue
                visited.add(host)
                extra.append((label, url, host))
                if len(extra) == 2:
                    break
            results.extend(pool.map(inspect, extra))
    found = sorted((r[0] for r in results if r), reverse=True)
    if results and not found:
        raise ValueError("No pages readable")
    prior = job.get("seen") or []
    entries = {
        pages.digest(url + excerpt): (
            finding(title, url, name, excerpt) if broad else f"{title} · {name}\n{url}\n{excerpt}"
        )
        for _, title, url, excerpt, name in found
    }
    fresh = [v for key, v in entries.items() if key not in prior]
    body = "\n\n".join(fresh)
    if broad and body:
        rows = []
        for _, title, url, excerpt, name in found:
            if pages.digest(url + excerpt) in prior:
                continue
            detail = finding(title, url, name, excerpt).partition("\n\n")[2]
            rows.append((title, url, detail))
        body = research_reply(job["objective"], rows, watch=True, followup=bool(prior))
    result = dict(
        fingerprint=pages.digest(str(sorted(entries))),
        seen=list(dict.fromkeys([*entries, *prior]))[:120],
        novel=bool(body),
        checked=len(indexes) + general - missed + len(found),
        unavailable=missed + len(results) - len(found),
        body=body or "No matches yet.",
    )
    if broad and (refreshed or not indexes):
        result["page_state"] = {
            "destinations": [[title, url] for title, url, _ in choices[:20]],
            "discovery": "live" if refreshed else "saved",
        }
    return result
