"""Read-only public pages. No account cookies, browser sessions or redirects."""

import hashlib
import http.client
import ipaddress
import re
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

AGENT = "AedrovaBud"
DIRECTORY = (
    "https://www.techstars.com/accelerators",
    "https://www.ycombinator.com/apply",
    "https://www.startupgrind.com/events/",
)
LIMIT = 1_500_000
_lock = threading.Lock()
_hosts = {}


def target(url):
    if len(url) > 180 or not re.fullmatch(r"https://[A-Za-z0-9.-]+(?:/[a-zA-Z0-9._~/%+-]*)?", url):
        raise ValueError("Use a public HTTPS page without query parameters")
    parts = urlsplit(url)
    host = parts.hostname or ""
    if not re.fullmatch(r"(?:[a-z0-9][a-z0-9-]{0,62}\.)+[a-z]{2,63}", host) or host.endswith(
        (".local", ".internal", ".localhost", ".home.arpa")
    ):
        raise ValueError("Public hostname required")
    return host, parts.path or "/"


def address(host):
    answers = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)
    ips = [ipaddress.IPv4Address(row[4][0]) for row in answers]
    if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in ips):
        raise ValueError("Public IPv4 addresses only")
    return str(ips[0])


class Pinned(http.client.HTTPSConnection):
    def __init__(self, host, ip):
        super().__init__(host, 443, timeout=6, context=ssl.create_default_context())
        self.ip = ip

    def connect(self):
        # The original host is used for SNI and certificate verification only.
        with socket.create_connection((self.ip, 443), timeout=self.timeout) as sock:
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


def get(host, ip, path, headers, *, script=False):
    conn = Pinned(host, ip)
    try:
        conn.request(
            "GET", path, headers={"User-Agent": AGENT, "Accept-Encoding": "identity", **headers}
        )
        response = conn.getresponse()
        if response.status in (429, 503):
            value = response.getheader("Retry-After", "")
            block(host, max(60, min(86400, int(value))) if value.isdigit() else 300)
        if response.status != 200:
            return response.status, {}, ""
        if response.getheader("Content-Encoding", "identity").lower() != "identity":
            raise ValueError("Unsupported encoding")
        if response.headers.get_content_type() not in (
            ("application/javascript", "text/javascript", "application/x-javascript")
            if script
            else (
                "text/html",
                "text/plain",
                "application/xhtml+xml",
            )
        ):
            raise ValueError("Unsupported content")
        raw = bytearray()
        deadline = time.monotonic() + 10
        while chunk := response.read1(32768):
            raw.extend(chunk)
            if len(raw) > LIMIT or time.monotonic() > deadline:
                raise ValueError("Page budget reached")
        if response.length:
            raise ValueError("Incomplete response")
        return 200, dict(response.headers.items()), raw.decode("utf8", "replace")
    finally:
        conn.close()


def block(host, delay):
    with _lock:
        _hosts[host] = max(_hosts.get(host, 0), time.monotonic() + delay)


class Visible(HTMLParser):
    def __init__(self):
        super().__init__()
        self.skip = []
        self.links = []
        self.anchor = None
        self.lines = []
        self.buffer = []

    def flush(self):
        line = " ".join(" ".join(self.buffer).split())
        self.buffer.clear()
        if line and len(self.lines) < 1500:
            self.lines.append(line[:600])

    def handle_starttag(self, tag, attrs):
        if tag == "a" and not self.skip and len(self.links) < 64:
            attr = dict(attrs)
            href = attr.get("href")
            if href and len(href) <= 300 and "nofollow" not in (attr.get("rel") or "").lower():
                self.anchor = (href, [])
        if tag in ("script", "style", "noscript", "svg", "nav", "footer", "template", "iframe"):
            self.skip.append(tag)
        if tag in ("p", "div", "li", "br", "h1", "h2", "h3", "tr", "section"):
            self.flush()

    def handle_endtag(self, tag):
        if tag == "a" and self.anchor:
            href, parts = self.anchor
            self.anchor = None
            label = " ".join(" ".join(parts).split())[:180]
            if label:
                self.links.append((label, href))
        if self.skip and self.skip[-1] == tag:
            self.skip.pop()
        if tag in ("p", "div", "li", "h1", "h2", "h3", "title", "tr", "section"):
            self.flush()

    def handle_data(self, data):
        if not self.skip:
            self.buffer.append(data)
            if self.anchor:
                self.anchor[1].append(data)


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def read_page(url, previous):
    host, path = target(url)
    with _lock:
        now = time.monotonic()
        if _hosts.get(host, 0) > now:
            raise ValueError("Source cooling down")
        if len(_hosts) >= 2048:
            for key in list(_hosts):
                if _hosts[key] <= now:
                    del _hosts[key]
            if len(_hosts) >= 2048:
                raise ValueError("Host budget reached")
        _hosts[host] = now + 30
    ip = address(host)
    code, _, rules = get(host, ip, "/robots.txt", {})
    robot = None
    if code == 200:
        robot = RobotFileParser()
        robot.parse(rules.splitlines())
        if not robot.can_fetch(AGENT, url):
            raise PermissionError("Source declined")
        delay = robot.crawl_delay(AGENT) or 0
        if delay > 10:
            raise PermissionError("Source requires longer crawl delay")
        time.sleep(delay)
    elif code not in (404, 410):
        raise PermissionError("Could not confirm public access")
    headers = {}
    for key, request_header in (("etag", "If-None-Match"), ("modified", "If-Modified-Since")):
        value = previous.get(key)
        if not previous.get("rendered") and value and re.fullmatch(r"[ -~]{1,200}", value):
            headers[request_header] = value
    code, meta, html = get(host, ip, path, headers)
    if code == 304 and previous.get("digest") and headers:
        return previous, []
    if code != 200:
        raise ValueError("Page unavailable")
    parser = Visible()
    parser.feed(html)
    parser.close()
    parser.flush()
    lines = list(dict.fromkeys(parser.lines))
    rendered = False
    if "<script" in html.lower() and (
        len(" ".join(lines)) < 48 or "enable javascript" in html.lower() or "/js/" in path
    ):
        from .discovery import render

        try:
            visible = render(url, html, ip, robot)
        except Exception as exc:
            raise ValueError("Could not render scripts") from exc
        lines = list(
            dict.fromkeys(line.strip()[:600] for line in visible.splitlines() if line.strip())
        )[:1500]
        rendered = True
    if len(" ".join(lines)) < 48:
        raise ValueError("Insufficient page evidence")
    meta = {k.lower(): v[:200] for k, v in meta.items()}
    result = dict(
        rendered=rendered,
        digest=digest("\n".join(lines)),
        etag=meta.get("etag"),
        modified=meta.get("last-modified"),
    )
    links = []
    for label, href in parser.links:
        try:
            link = urljoin(url, href).split("#")[0]
            if target(link)[0] != host:
                links.append((label, link))
        except ValueError:
            continue
    result["_links"] = links
    return result, lines


_directory_locks = {url: threading.Lock() for url in DIRECTORY}
_cache = {}


def directory_page(url):
    # Only fixed public URLs share responses. Never cache private filters or histories here.
    with _directory_locks[url]:
        expires, result = _cache.get(url, (0, None))
        if expires <= time.monotonic():
            result = read_page(url, {})
            _cache[url] = time.monotonic() + 90, result
        return result[0].copy(), result[1]


def watch(job):
    from .discovery import score as relevance

    direct = job["source"] == "Public page"
    urls = (job["objective"],) if direct else DIRECTORY
    prior = job.get("page_state") or {}
    state = dict(prior)
    words = set(re.findall(r"[a-z0-9]{3,}", job["objective"].lower())) - {
        "the",
        "our",
        "and",
        "for",
        "with",
        "that",
        "can",
        "are",
        "find",
        "startup",
        "startups",
        "events",
        "programs",
        "opportunities",
    }
    reports = []
    failures = 0
    observed = 0
    jobs = {}
    if not direct:
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = {url: pool.submit(directory_page, url) for url in urls}
    for url in urls:
        old = prior.get(url, {})
        try:
            data, lines = read_page(url, old) if direct else jobs[url].result()
        except (ValueError, OSError, http.client.HTTPException):
            failures += 1
            continue
        observed += 1
        if not lines:
            continue
        indexed = {digest(line)[:24]: line for line in lines}
        seen = set(old.get("lines", []))
        fresh = [line for key, line in indexed.items() if key not in seen]
        data["lines"] = list(indexed)
        state[url] = {k: v for k, v in data.items() if k != "_links"}
        if data["digest"] == old.get("digest"):
            continue

        def score(line):
            terms = set(re.findall("[a-z0-9]+", line.lower()))
            return (
                relevance(job, line)
                + len(terms & words) * 5
                + len(
                    terms
                    & {
                        "deadline",
                        "apply",
                        "application",
                        "saturday",
                        "sunday",
                        "eligible",
                        "pricing",
                        "price",
                        "monthly",
                        "annual",
                        "release",
                        "launch",
                        "applications",
                        "accelerator",
                        "founders",
                    }
                )
                + int("$" in line)
            )

        if not direct:
            fresh = [line for line in fresh if score(line) > 0 and len(line) > 12]
        if not fresh:
            if direct and seen - set(indexed):
                reports.append(f"{url}\nPreviously visible text was removed. Review the page.")
            continue
        from .meaning import similarities

        shortlist = sorted(fresh, key=score, reverse=True)[:24]
        matches = similarities(job, shortlist)
        lead = sorted(
            shortlist, key=lambda line: score(line) + 32 * matches.get(line, 0), reverse=True
        )[:5]
        reports.append(url + "\n" + "\n".join("• " + line[:225] for line in lead))
    if not observed:
        raise ValueError("No readable sources")
    body = "\n\n".join(reports) or "No matches yet."
    if reports and not direct:
        body += "\nConfirm dates and eligibility on the organizer’s page."
    fingerprint = digest("|".join(state.get(url, {}).get("digest", "") for url in urls))
    return dict(
        page_state=state,
        fingerprint=fingerprint,
        body=body,
        novel=bool(reports),
        checked=observed,
        unavailable=failures,
    )
