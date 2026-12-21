"""Public-source monitors. Read-only indexes and public HTTPS pages."""

import hashlib
import json
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
from sqlalchemy import text

from . import pages


def discover(client, source, topic):
    """Return stable IDs, dates and primary links. External text is never a tool call."""
    if source == "Research papers":
        response = client.get(
            "https://api.openalex.org/works",
            params={
                "search": topic,
                "sort": "publication_date:desc",
                "per_page": 5,
                "select": "id,title,publication_date",
            },
        )
        response.raise_for_status()
        rows = response.json()["results"]
        return [
            (r["id"], r["title"], r["publication_date"], r["id"])
            for r in rows
            if re.fullmatch(r"https://openalex.org/W[0-9]+", r.get("id") or "") and r.get("title")
        ]
    if source == "Open source":
        response = client.get(
            "https://api.github.com/search/repositories",
            params={"q": topic, "sort": "stars", "per_page": 5},
        )
        response.raise_for_status()
        data = response.json()
        if data.get("incomplete_results"):
            raise ValueError("Incomplete repository search")
        return [
            (
                str(int(r["id"])),
                r["full_name"] + " · " + (r.get("description") or ""),
                r["created_at"],
                "https://github.com/" + r["full_name"],
            )
            for r in data["items"]
            if re.fullmatch(r"[a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+", r["full_name"])
        ]
    if source == "Hacker News":
        response = client.get(
            "https://hn.algolia.com/api/v1/search_by_date",
            params={"tags": "story", "query": topic, "hitsPerPage": 5},
        )
        response.raise_for_status()
        return [
            (
                str(int(r["objectID"])),
                r["title"],
                r["created_at"],
                "https://news.ycombinator.com/item?id=" + str(int(r["objectID"])),
            )
            for r in response.json()["hits"]
        ]
    raise ValueError("Unknown source")


# Version one ranks evidence locally. Never send a private profile to a public index.
METHODS = {
    "acquisition": (
        "Buyer signals",
        "customer buyer pilot adoption hiring sales pricing demand",
        "Check the buyer and pain point before adding a prospect.",
    ),
    "research": (
        "Evidence to verify",
        "study evidence dataset report review analysis",
        "Cross-check the strongest claim against an independent source.",
    ),
    "designer": (
        "Design changes",
        "design component figma accessibility layout interface ux",
        "Compare interaction states and accessibility.",
    ),
    "engineering": (
        "Technical changes",
        "release breaking migration fix performance api version",
        "Check compatibility and identify a regression test.",
    ),
    "product": (
        "Product signals",
        "feedback roadmap request feature launch onboarding",
        "Match the change to a customer problem and a success metric.",
    ),
    "fundraising": (
        "Funding leads",
        "grant accelerator investor capital funding deadline application",
        "Verify the official deadline and eligibility before applying.",
    ),
}


def rank(job, rows):
    method = METHODS.get(job.get("specialist"))
    if not method:
        return rows
    terms = set(method[1].split())
    return sorted(
        rows,
        key=lambda row: len(terms.intersection(re.findall(r"[a-z]+", row[-3].lower()))),
        reverse=True,
    )


def research(client, job):
    sources = ("Hacker News", "Research papers", "Open source")
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(discover, client, source, job["objective"]) for source in sources]
        groups = []
        for future in futures:
            try:
                groups.append(future.result())
            except (httpx.HTTPError, ValueError, KeyError, TypeError):
                groups.append(None)
        missed = groups.count(None)
        if missed == len(sources):
            raise ValueError("All indexes unavailable")
    # A partial outage must not look like removed evidence.
    rows = []
    for source, group in zip(sources, groups, strict=True):
        for key, title, date, url in group or []:
            clean = " ".join(title.split())[:160]
            rows.append((source, key, clean, date, url))
    previous = set(job.get("seen") or [])
    entries = {hashlib.sha256(json.dumps(row).encode()).hexdigest(): row for row in rows}
    fresh = [row for key, row in entries.items() if key not in previous]
    lines = []
    for source in sources:
        matches = sorted(
            (row for row in fresh if row[0] == source), key=lambda row: row[3], reverse=True
        )
        if matches:
            matches = rank(job, matches)
            lines.append(f"{source} · {len(matches)} new")
            lines.extend(f"{date} · {title}\n{url}" for _, _, title, date, url in matches)
    return {
        "fingerprint": hashlib.sha256(json.dumps(sorted(entries)).encode()).hexdigest(),
        "seen": list(dict.fromkeys([*entries, *(job.get("seen") or [])]))[:120],
        "novel": bool(fresh),
        "checked": len(sources) - missed,
        "unavailable": missed,
        "body": "\n".join(lines) or "No matches yet.",
    }


def read_source(client, job):
    if job.get("method_version", 1) != 1:
        raise ValueError("Unknown mission method")
    if job["source"] in ("Web discovery", "Public web"):
        from .discovery import search

        result = search(client, job)
    elif job["source"] in ("Public page", "Startup opportunities"):
        result = pages.watch(job)
    else:
        result = collect(client, job)
    result.setdefault("checked", 1)
    result.setdefault("unavailable", 0)
    method = METHODS.get(job.get("specialist"))
    if method and result["body"] != "No matches yet.":
        result["body"] = method[0] + " · " + method[2] + "\n" + result["body"]
    result["body"] = result["body"][:5740]
    return result


def collect(client, job):
    if job["source"] == "Cross-source":
        return research(client, job)
    query = job["objective"]
    if job["source"] == "GitHub":
        if not re.fullmatch(r"[\w-]+/[\w.-]+", query, re.ASCII) or query.endswith(("/.", "/..")):
            raise ValueError("Use owner/repository")
        response = client.get(
            f"https://api.github.com/repos/{query}/releases", params={"per_page": 5}
        )
        response.raise_for_status()
        items = [
            (
                str(r["id"]),
                r["name"] or r["tag_name"],
                r["published_at"],
                f"https://github.com/{query}/releases",
            )
            for r in response.json()[:5]
        ]
    else:
        items = discover(client, job["source"], query)
    canonical = sorted(
        (key, " ".join(title.split())[:250], date, url) for key, title, date, url in items
    )
    entries = {hashlib.sha256(json.dumps(row).encode()).hexdigest(): row for row in canonical}
    previous = job.get("seen") or []
    fresh = [row for key, row in entries.items() if key not in previous]
    return {
        "seen": list(dict.fromkeys([*entries, *previous]))[:120],
        "novel": bool(fresh),
        "fingerprint": hashlib.sha256(json.dumps(canonical).encode()).hexdigest(),
        "body": "\n".join(f"{date} · {title}\n{url}" for _, title, date, url in rank(job, fresh))
        or "No matches yet.",
    }


_limits = {}
_budget_lock = threading.Lock()


def pace(request):
    host = request.url.host
    with _budget_lock:
        now = time.monotonic()
        slot = max(now, _limits.get(host, 0))
        if slot - now > 25:
            raise httpx.RequestError("Source cooling down")
        _limits[host] = slot + (7 if host in ("api.github.com", "api.gdeltproject.org") else 1)
    time.sleep(slot - now)
    with _budget_lock:
        if _limits.get(("blocked", host), 0) > time.monotonic():
            raise httpx.RequestError("Source cooling down")


def cooldown(response):
    if response.status_code in (429, 503, 403):
        delay = response.headers.get("retry-after", "")
        seconds = min(86400, int(delay)) if delay.isdigit() else 300
        host = response.request.url.host
        with _budget_lock:
            _limits[host] = _limits["blocked", host] = max(
                _limits.get(host, 0), time.monotonic() + max(60, seconds)
            )


class PersonalScheduler:
    def __init__(self, store):
        self.store = store
        self.next_check = 0

    def exchange(self, lease, result=None):
        with self.store.tx(write=True) as db:
            return db.execute(
                text(
                    "select public.personal_mission_tick(cast(:lease as uuid),"
                    "cast(:result as jsonb))"
                ),
                {"lease": lease, "result": json.dumps(result) if result is not None else None},
            ).scalar_one()

    def tick(self):
        if time.monotonic() < self.next_check:
            return
        self.next_check = time.monotonic() + 5
        lease = str(uuid4())
        job = self.exchange(lease)
        if not job:
            return
        self.run(lease, job)

    def serve(self, stop):
        with ThreadPoolExecutor(max_workers=4) as pool:
            active = set()
            while not stop.is_set():
                try:
                    for future in list(active):
                        if future.done():
                            active.remove(future)
                            future.result()
                    while len(active) < 4 and not stop.is_set():
                        lease = str(uuid4())
                        job = self.exchange(lease)
                        if not job:
                            break
                        active.add(pool.submit(self.run, lease, job))
                except Exception as exc:
                    logging.getLogger(__name__).warning(
                        "Monitor unavailable (%s)", type(exc).__name__
                    )
                stop.wait(5)

    def run(self, lease, job):
        started = time.monotonic()
        try:
            with httpx.Client(
                timeout=8,
                event_hooks={"request": [pace], "response": [cooldown]},
                follow_redirects=False,
                trust_env=False,
            ) as client:
                result = read_source(client, job)
                result["elapsed_ms"] = int(1000 * (time.monotonic() - started))
        except Exception as exc:
            logging.getLogger(__name__).warning("Mission source failed (%s)", type(exc).__name__)
            result = {}
        changed = self.exchange(lease, result)
        if changed is not None:
            logging.getLogger(__name__).info(
                "Personal mission settled source=%s success=%s changed=%s",
                job["source"],
                bool(result),
                changed,
            )
