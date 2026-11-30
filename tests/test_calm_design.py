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


def test_home_alternates_light_and_dark_chapters(site):
    page = html(site)

    def classes(anchor):
        tag = re.search(rf'<(?:section|article)[^>]*id="{anchor}"[^>]*>', page)[0]
        return re.search(r'class="([^"]*)"', tag)[1].split()

    assert "band-dark" in classes("how-it-works")
    assert "band-dark" not in classes("build-evidence")
    assert "band-dark" in classes("ai-teammates")
    assert "band-dark" not in classes("meetings")
    assert re.search(r'<section class="visual-cta band-dark"', page)
    assert re.search(r'<footer id="footer" class="trust-footer[^"]*band-dark', page)
    assert [page.index(f'id="{a}"') for a in ("how-it-works", "build-evidence", "features")] == (
        sorted(page.index(f'id="{a}"') for a in ("how-it-works", "build-evidence", "features"))
    )


def test_conversation_and_building_are_shown_with_the_real_app(site):
    page = html(site)

    for name in ("shot-thread", "shot-build"):
        for theme in ("light", "dark"):
            assert f"/static/{name}-{theme}.webp" in page
            assert site.get(f"/static/{name}-{theme}.webp").status_code == 200
    assert page.count("shown with sample data") >= 3
    assert "Applying changes and publishing require approval" in page
    # Permission-heavy ideas stay as labelled illustrations.
    assert "Illustrated notes" in page and "Illustrated connections" in page


CONTRAST = """() => {
  const rgb = value => (value.match(/[\\d.]+/g) || []).map(Number);
  const light = c => { const [r, g, b] = c.slice(0, 3).map(v => { v /= 255;
      return v <= .03928 ? v / 12.92 : ((v + .055) / 1.055) ** 2.4; });
    return .2126 * r + .7152 * g + .0722 * b; };
  const behind = el => { for (; el; el = el.parentElement) {
      const style = getComputedStyle(el), c = rgb(style.backgroundColor);
      if (style.backgroundImage !== 'none') return null;
      if (c.length === 3 || c[3] >= .95) return c; } return null; };
  return [...document.querySelectorAll('h1,h2,h3,p,li,a,button,summary,figcaption,small,label')]
    .filter(el => [...el.childNodes].some(n => n.nodeType === 3 && n.textContent.trim().length > 1))
    .filter(el => { const b = el.getBoundingClientRect(), seen = getComputedStyle(el);
      const skip = '[hidden], .skip, .feature-scene, .nav, .mobile-workspace-preview, :disabled';
      return b.width > 1 && b.height > 1 && !el.closest(skip) && seen.visibility !== 'hidden'; })
    .map(el => { const back = behind(el), ink = rgb(getComputedStyle(el).color);
      if (!back || ink.length > 3 && ink[3] < .9) return null;
      const [a, b] = [light(ink), light(back)].sort((x, y) => y - x);
      const ratio = (a + .05) / (b + .05);
      return ratio < 4.4 ? el.tagName + ' ' + ratio.toFixed(2) + ' '
        + el.textContent.trim().slice(0, 30) : null; })
    .filter(Boolean);
}"""


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("path", PAGES)
def test_text_stands_out_from_whatever_is_behind_it(browser, site, path, theme):
    page, _ = open_page(browser, site, path, 1280)
    try:
        page.evaluate(f"document.documentElement.dataset.theme='{theme}'")
        page.wait_for_timeout(250)
        assert page.evaluate(CONTRAST) == []
    finally:
        page.close()


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_one_signature_moment_the_app_grows_into_place(browser, site, motion):
    page, _ = open_page(browser, site, "/", 1280, reduced_motion=motion)
    try:
        read = """() => { const el = document.querySelector('.hero-product picture');
            return [getComputedStyle(el).animationName,
                    new DOMMatrix(getComputedStyle(el).transform).a]; }"""
        name, scale = page.evaluate(read)
        if motion == "reduce":
            assert name == "none" and scale == 1
        else:
            assert name == "product-arrive" and scale < 1
            page.evaluate("window.scrollTo({top: 600, behavior: 'instant'})")
            page.wait_for_timeout(200)
            assert page.evaluate(read)[1] > scale
        others = page.evaluate(
            """() => document.getAnimations().map(a => a.animationName)
                .filter(n => n && n !== 'product-arrive')"""
        )
        assert others == []
    finally:
        page.close()


def test_dark_theme_keeps_the_chapters_distinct(browser, site):
    page, _ = open_page(browser, site, "/", 1280)
    try:
        page.evaluate("document.documentElement.dataset.theme='dark'")
        page.wait_for_timeout(250)
        colours = page.evaluate(
            """() => ['#how-it-works', '#build-evidence'].map(
                s => getComputedStyle(document.querySelector(s)).backgroundColor)"""
        )
        assert colours[0] != colours[1]
    finally:
        page.close()


@pytest.mark.parametrize("width", [390, 1440, 1920])
@pytest.mark.parametrize("path", ["/", "/plans"])
def test_dark_chapters_reach_both_edges(browser, site, path, width):
    page, _ = open_page(browser, site, path, width)
    try:
        gaps = page.evaluate(
            """() => [...document.querySelectorAll('.band-dark')].map(el => {
                const b = el.getBoundingClientRect();
                return [el.id || el.className, Math.round(b.left),
                        Math.round(document.documentElement.clientWidth - b.right)]; })
                .filter(row => row[1] || row[2])"""
        )
        assert gaps == []
    finally:
        page.close()
