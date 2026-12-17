"""Discover public destinations from a general web query without account cookies."""

from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

ENDPOINT = "https://html.duckduckgo.com/html/"


class Results(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = {}
        self.href = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag != "a":
            return
        fields = dict(attrs)
        self.href = None
        self.parts = []
        if "result__a" in (fields.get("class") or "").split():
            self.href = fields.get("href")

    def handle_data(self, text):
        if self.href:
            self.parts.append(text)

    def handle_endtag(self, tag):
        if tag != "a" or not self.href:
            return
        url, self.href = self.href, None
        try:
            parts = urlsplit(url)
            if parts.hostname == "duckduckgo.com" and parts.path == "/l/":
                url = parse_qs(parts.query, max_num_fields=16).get("uddg", [""])[0]
            url = url.split("#")[0]
            parts = urlsplit(url)
            title = " ".join(" ".join(self.parts).split())[:180]
            if (
                title
                and parts.scheme == "https"
                and parts.hostname
                and not parts.username
                and not parts.password
                and not parts.port
                and not parts.query
                and not parts.hostname.endswith(("duckduckgo.com", ".internal", ".local"))
                and len(url) <= 180
                and len(self.rows) < 20
            ):
                self.rows.setdefault(url, title)
        except ValueError:
            return


def discover_web(client, topic):
    parser = Results()
    with client.stream(
        "GET", ENDPOINT, params={"q": topic}, headers={"User-Agent": "AedrovaBud", "Cookie": ""}
    ) as response:
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError("Web search unavailable")
        raw = bytearray()
        for chunk in response.iter_bytes():
            raw.extend(chunk)
            if len(raw) > 1_000_000:
                raise ValueError("Search response too large")
    parser.feed(raw.decode("utf8", "replace"))
    parser.close()
    if not parser.rows:
        raise ValueError("No usable web results")
    return [(title, url) for url, title in parser.rows.items()]
