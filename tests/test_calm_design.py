"""The public site stays calm, readable and easy to tap. In-process only; no provider calls."""

import re
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright
from test_preparation_browser import CHROME

from aedrova_site.app import create_app
from aedrova_site.config import Config

PAGES = [
    "/",
    "/plans",
    "/product",
    "/team",
    "/about",
    "/faq",
    "/support",
    "/enterprise",
    "/waitlist",
    "/privacy",
    "/terms",
]


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    database = tmp_path_factory.mktemp("calm") / "site.sqlite3"
    app = create_app(Config(database=f"sqlite:///{database}", waitlist_only=True))
    with TestClient(app) as client:
        yield client


def html(site, path="/"):
    response = site.get(path)
    assert response.status_code == 200, path
    return response.text


def test_home_leads_with_the_real_app_instead_of_video(site):
    page = html(site)

    assert "<video" not in page and 'class="cinema"' not in page
    assert "/static/app-light.webp" in page and "/static/app-dark.webp" in page
    assert "shown with sample data" in page
    for name in ("app-light.webp", "app-dark.webp", "app-light-small.webp"):
        assert site.get("/static/" + name).status_code == 200


def test_availability_is_plain_text_above_one_button(site):
    page = html(site)

    assert re.search(r'<p class="hero-availability">Coming soon for Mac and Windows</p>', page)
    action = re.search(r'<a class="button hero-cta" href="/waitlist">(.*?)</a>', page, re.S)
    assert action and "Coming soon" not in action[1]
    assert "hero-entry" not in page


def test_buds_appear_only_where_the_page_talks_about_them(site):
    page = html(site)

    for gone in ("page-buds", "footer-bud", "hero-bud", "bud-peek"):
        assert gone not in page
    assert 'class="visual-cta"><span class="site-bud' not in page
    assert "page-buds" not in html(site, "/plans") and "visual-buds" not in html(site, "/faq")


def test_head_is_ready_for_phones_and_the_new_look(site):
    page = html(site)

    assert "viewport-fit=cover" in page
    assert page.index("/static/site.css") < page.index("/static/refine.css")
    assert "nav-glass" not in page and "navigation-contrast" not in page


def test_going_home_keeps_your_place(site):
    script = site.get("/static/site.js").text

    assert "scrollRestoration='manual'" not in script
    assert 'meta[name="theme-color"]' in script  # the browser bar follows the chosen theme


@pytest.fixture(scope="module")
def browser(site):
    if not CHROME.exists():
        pytest.skip("Local browser binary unavailable")
    with sync_playwright() as pw:
        instance = pw.chromium.launch(executable_path=str(CHROME), headless=True)
        yield instance
        instance.close()


def open_page(browser, site, path, width, **options):
    page = browser.new_page(viewport={"width": width, "height": 844}, **options)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def route(request):
        url = urlsplit(request.request.url)
        if url.hostname != "aedrova.test":
            return request.abort()
        response = site.request(
            request.request.method,
            url.path + ("?" + url.query if url.query else ""),
            headers={
                k: v
                for k, v in request.request.headers.items()
                if k.lower() not in {"host", "cookie", "content-length", "origin"}
            },
        )
        request.fulfill(
            status=response.status_code,
            body=response.content,
            headers={
                k: v
                for k, v in response.headers.items()
                if k not in {"content-encoding", "transfer-encoding", "content-length"}
            },
        )

    page.route("**/*", route)
    page.goto("https://aedrova.test" + path)
    page.wait_for_load_state("load")
    return page, errors


VISIBLE_TEXT = """() => [...document.querySelectorAll('body *')].filter(el => {
    if (![...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim().length > 1))
        return false;
    const box = el.getBoundingClientRect(), style = getComputedStyle(el);
    return box.width > 1 && box.height > 1 && style.visibility !== 'hidden'
        && !el.closest('[hidden], .skip, .preparation, svg');
}).filter(el => parseFloat(getComputedStyle(el).fontSize) < 11.9)
  .map(el => el.tagName + '.' + el.className + ' ' + getComputedStyle(el).fontSize + ' '
      + el.textContent.trim().slice(0, 30))"""


@pytest.mark.parametrize("width", [1280, 390])
@pytest.mark.parametrize("path", PAGES)
def test_every_page_reads_comfortably(browser, site, path, width):
    page, errors = open_page(browser, site, path, width)
    try:
        page.wait_for_timeout(100)
        assert page.evaluate(VISIBLE_TEXT) == []
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        endless = page.evaluate(
            """() => document.getAnimations()
                .filter(a => a.effect.getTiming().iterations === Infinity
                    && a.playState === 'running')
                .map(a => a.animationName)"""
        )
        assert endless == []
        assert errors == []
    finally:
        page.close()


@pytest.mark.parametrize("path", ["/", "/plans", "/product"])
def test_the_header_is_frosted_and_never_warps_the_page(browser, site, path):
    page, _ = open_page(browser, site, path, 1280)
    try:
        page.evaluate("window.scrollTo({top: 700, behavior: 'instant'})")
        page.wait_for_timeout(200)
        style = page.evaluate(
            """() => { const s = getComputedStyle(document.querySelector('.nav'));
                return {background: s.backgroundColor, filter: s.backdropFilter,
                        color: getComputedStyle(document.querySelector('.nav .wordmark')).color,
                        text: getComputedStyle(document.body).color}; }"""
        )
        numbers = re.findall(r"[\d.]+", style["background"])
        assert float(numbers[-1]) >= 0.7 if len(numbers) >= 4 else True
        assert "url(" not in style["filter"] and "blur(20px)" in style["filter"]
        assert style["color"] == style["text"]  # the logo is the page's own ink
    finally:
        page.close()


@pytest.mark.parametrize("path", ["/", "/plans", "/support"])
def test_controls_are_big_enough_to_tap_on_a_phone(browser, site, path):
    page, _ = open_page(browser, site, path, 390, has_touch=True)
    try:
        small = page.evaluate(
            """() => [...document.querySelectorAll(
                    'a.button, button, summary, select, .footer-columns a, .menu-toggle')]
                .filter(el => { const b = el.getBoundingClientRect();
                    return b.width > 1 && b.height > 1 && !el.closest('[hidden]'); })
                .filter(el => el.getBoundingClientRect().height < 43.5)
                .map(el => el.className + ' ' + el.textContent.trim().slice(0, 24))"""
        )
        assert small == []
    finally:
        page.close()


def test_words_are_never_hidden_waiting_to_scroll(browser, site):
    page, _ = open_page(browser, site, "/", 1280)
    try:
        hidden = page.evaluate(
            """() => [...document.querySelectorAll('.reveal, h1, h2, p')]
                .filter(el => el.textContent.trim() && getComputedStyle(el).opacity < 1)
                .map(el => el.textContent.trim().slice(0, 30))"""
        )
        assert hidden == []
    finally:
        page.close()
