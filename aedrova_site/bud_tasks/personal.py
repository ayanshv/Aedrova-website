"""Public-source monitors. No browser, login, model or user-supplied destination."""

import hashlib
import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import httpx
from sqlalchemy import text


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


def research(client, job):
    sources = ("Hacker News", "Research papers", "Open source")
    with ThreadPoolExecutor(max_workers=3) as pool:
        groups = list(pool.map(lambda source: discover(client, source, job["objective"]), sources))
    # A partial outage must not look like removed evidence.
    rows = []
    for source, group in zip(sources, groups, strict=True):
        for key, title, date, url in group:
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
            lines.append(f"{source} · {len(matches)} new")
            lines.extend(f"{date} · {title}\n{url}" for _, _, title, date, url in matches)
    return {
        "fingerprint": hashlib.sha256(json.dumps(sorted(entries)).encode()).hexdigest(),
        "seen": list(dict.fromkeys([*entries, *(job.get("seen") or [])]))[:120],
        "novel": bool(fresh),
        "body": "\n".join(lines) or "No matches yet.",
    }


def read_source(client, job):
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
    return {
        "fingerprint": hashlib.sha256(json.dumps(canonical).encode()).hexdigest(),
        "body": "\n".join(f"{date} · {title}\n{url}" for _, title, date, url in canonical)
        or "No matches yet.",
    }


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
        self.next_check = time.monotonic() + 30
        lease = str(uuid4())
        job = self.exchange(lease)
        if not job:
            return
        try:
            with httpx.Client(timeout=8, follow_redirects=False, trust_env=False) as client:
                result = read_source(client, job)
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
