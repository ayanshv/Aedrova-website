"""The public site stays calm, readable and easy to tap. In-process only; no provider calls."""

import re
from pathlib import Path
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
    # One visitor loading hundreds of pages in a minute is this file, not a person. The request
    # limit has its own tests; here it only made results depend on how fast the machine is.
    app.state.store.rate_limit = lambda *args, **kwargs: None
    with TestClient(app) as client:
        yield client


def html(site, path="/"):
    response = site.get(path)
    assert response.status_code == 200, path
    return response.text


def test_home_opens_on_the_film_and_then_the_real_app(site):
    page = html(site)

    videos = re.findall(r"<video[^>]*>", page)
    assert len(videos) == 2
    for part in (
        "muted",
        "loop",
        "playsinline",
        'preload="none"',
        'poster="/static/overhead-pedestrians.jpg"',
        'data-src="/static/overhead-pedestrians.mp4"',
    ):
        assert part in videos[0], part
    assert " src=" not in videos[0]  # nothing downloads until it is allowed to play
    assert 'class="film-toggle"' in page
    assert page.index("film-video") < page.index("demo-video")
    assert "An animated demo of Aedrova with sample data" in page
    for gone in ("hero-facts", "hero-scroll", "Discover more"):
        assert gone not in page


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


def open_page(browser, site, path, width, height=844, **options):
    page = browser.new_page(viewport={"width": width, "height": height}, **options)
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
        page.wait_for_timeout(1500)  # past the opening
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
        page.wait_for_timeout(1500)  # past the opening
        hidden = page.evaluate(
            """() => [...document.querySelectorAll('.reveal, h1, h2, p')]
                .filter(el => el.textContent.trim() && getComputedStyle(el).opacity < 1)
                .map(el => el.textContent.trim().slice(0, 30))"""
        )
        assert hidden == []
    finally:
        page.close()


def test_home_tells_one_story_in_one_light(site):
    page = html(site)

    anchors = (
        "how-it-works",
        "build-evidence",
        "ai-teammates",
        "features",
        "meetings",
        "product-memory",
        "questions",
        "meet-the-team",
    )
    assert [page.index(f'id="{a}"') for a in anchors] == sorted(
        page.index(f'id="{a}"') for a in anchors
    )
    # The Buds sit in the same light as everything else, not in a band of their own.
    assert re.search(r'<section class="story-section buds-band" id="ai-teammates"', page)
    assert "band-dark" not in page.split('id="ai-teammates"')[1].split("</section>")[0]
    # The ending follows the theme, like the app: light wash by day.
    assert re.search(r'<section class="story-cta" ', page)
    # On the home page the footer carries the closing gradient to the bottom of the page.
    assert re.search(r'<footer id="footer" class="trust-footer[^"]*page-end', page)
    assert re.search(r'<footer id="footer" class="trust-footer[^"]*page-end', html(site, "/plans"))


@pytest.mark.parametrize("width", [1440, 1024, 800, 699, 528, 390])
def test_the_app_screenshot_is_never_cut_off(browser, site, width):
    page, _ = open_page(browser, site, "/", width)
    try:
        cut = page.evaluate(
            """() => { const img = [...document.querySelectorAll('.device-shot img')]
                    .find(el => getComputedStyle(el).display !== 'none');
                const i = img.getBoundingClientRect();
                const w = img.closest('.app-window').getBoundingClientRect();
                return [w.left - i.left, i.right - w.right, w.top - i.top, i.bottom - w.bottom]
                    .filter(over => over > 1); }"""
        )
        assert cut == []
    finally:
        page.close()


def test_the_real_app_is_shown_and_drawings_are_labelled(site):
    page = html(site)

    for theme in ("light", "dark"):
        assert f"/static/shot-thread-{theme}.webp" in page
        assert site.get(f"/static/shot-thread-{theme}.webp").status_code == 200
    assert "shown with sample data" in page
    assert "Applying changes and publishing require approval" in page
    for label in (
        "Illustrated build",
        "Illustrated review",
        "Illustrated replies",
        "Illustrated notes",
        "Illustrated connections",
    ):
        assert label in page, label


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
        read = """() => { const el = document.querySelector('.demo-stage');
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
                .filter(n => n && !/^(product|tool|hero)-/.test(n))"""
        )
        assert others == []
    finally:
        page.close()


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_the_story_and_its_ending_follow_the_theme(browser, site, theme):
    page, _ = open_page(browser, site, "/", 1280)
    try:
        page.evaluate(f"document.documentElement.dataset.theme='{theme}'")
        page.wait_for_timeout(250)
        tile, ending = page.evaluate(
            """[getComputedStyle(document.querySelector('.story-questions')).color,
                 getComputedStyle(document.querySelector('.story-cta')).backgroundColor]"""
        )
        assert tile == ("rgb(32, 36, 44)" if theme == "light" else "rgb(245, 246, 248)")
        # The ending's canvas is near white by day; by night it is the story's dark canvas.
        brightest = max(int(v) for v in re.findall(r"\d+", ending)[:3])
        assert brightest > 240 if theme == "light" else brightest < 24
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


HEADER = """() => { const nav = document.querySelector('.nav');
    return [getComputedStyle(nav).backgroundColor,
            getComputedStyle(nav.querySelector('.wordmark')).color]; }"""


@pytest.mark.parametrize("width", [1280, 390])
def test_the_header_is_clear_over_the_film_and_solid_after_it(browser, site, width):
    page, errors = open_page(browser, site, "/", width)
    try:
        page.wait_for_timeout(300)
        background, ink = page.evaluate(HEADER)
        assert background == "rgba(0, 0, 0, 0)" and ink == "rgb(255, 255, 255)"
        page.evaluate("window.scrollTo({top: 2400, behavior: 'instant'})")
        page.wait_for_timeout(400)
        background, ink = page.evaluate(HEADER)
        assert background != "rgba(0, 0, 0, 0)" and ink != "rgb(255, 255, 255)"
        assert errors == []
    finally:
        page.close()


def test_the_phone_menu_stays_readable_over_the_film(browser, site):
    page, _ = open_page(browser, site, "/", 390)
    try:
        page.wait_for_timeout(300)
        page.click(".menu-toggle")
        colour = page.evaluate("getComputedStyle(document.querySelector('.menu-toggle')).color")
        assert colour != "rgb(255, 255, 255)"
    finally:
        page.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_the_app_rises_out_of_the_film(browser, site, width):
    page, _ = open_page(browser, site, "/", width)
    try:
        page.wait_for_timeout(1500)  # past the opening
        product = ".hero-product"
        film, top = page.evaluate(
            f"""[document.querySelector('.hero-film').getBoundingClientRect().bottom,
                 document.querySelector('{product}').getBoundingClientRect().top]"""
        )
        assert top < film - 60  # they overlap
        assert top < 844  # and the demo is already in sight
    finally:
        page.close()


def test_reduced_motion_holds_the_film_until_asked(browser, site):
    page, _ = open_page(browser, site, "/", 1280, reduced_motion="reduce")
    try:
        page.wait_for_timeout(300)
        video = "document.querySelector('.film-video')"
        assert page.evaluate(f"[{video}.paused, {video}.getAttribute('src')]") == [True, None]
        button = page.locator(".film-toggle")
        assert button.inner_text() == "Play motion"
        button.click()
        assert page.evaluate(f"{video}.getAttribute('src')").endswith("pedestrians.mp4")
    finally:
        page.close()


def test_the_header_turns_solid_before_words_slide_under_it(browser, site):
    page, _ = open_page(browser, site, "/", 1280)
    try:
        page.wait_for_timeout(300)
        for _ in range(2):  # down, up, and down again
            page.evaluate(
                """window.scrollTo({behavior: 'instant', top:
                    document.querySelector('h1').getBoundingClientRect().top + scrollY - 30})"""
            )
            page.wait_for_timeout(400)
            assert page.evaluate(HEADER)[0] != "rgba(0, 0, 0, 0)"
            page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
            page.wait_for_timeout(400)
            assert page.evaluate(HEADER)[0] == "rgba(0, 0, 0, 0)"
    finally:
        page.close()


BROKEN_WORDS = """() => [...document.querySelectorAll('h1,h2,h3,summary')]
  .filter(el => el.getClientRects().length && !el.closest('[hidden]'))
  .flatMap(el => { const walker = document.createTreeWalker(el, NodeFilter.SHOW_TEXT), bad = [];
    for (let node; (node = walker.nextNode());)
      for (const word of node.textContent.matchAll(/[A-Za-z’']+/g)) {
        const range = document.createRange();
        range.setStart(node, word.index);
        range.setEnd(node, word.index + word[0].length);
        const lines = new Set([...range.getClientRects()].map(r => Math.round(r.top)));
        if (lines.size > 1) bad.push(word[0]);
      }
    return bad; })"""


@pytest.mark.parametrize("width", [320, 390, 768, 1280, 1920, 2560])
@pytest.mark.parametrize("path", PAGES)
def test_no_word_is_ever_split_across_lines(browser, site, path, width):
    page, _ = open_page(browser, site, path, width)
    try:
        page.wait_for_timeout(150)
        assert page.evaluate(BROKEN_WORDS) == []
    finally:
        page.close()


@pytest.mark.parametrize("width", [390, 1280, 1920, 2560])
def test_home_sections_never_squeeze_their_content(browser, site, width):
    page, _ = open_page(browser, site, "/", width)
    try:
        narrow = page.evaluate(
            """() => [...document.querySelectorAll('.home-story > section, .home-story > div')]
                .filter(el => el.getClientRects().length)
                .map(el => { const s = getComputedStyle(el);
                    return [el.id || el.className, Math.round(el.clientWidth
                        - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight))]; })
                .filter(row => row[1] < Math.min(innerWidth - 48, 700))"""
        )
        assert narrow == []
    finally:
        page.close()


DEMO = """() => { const v = document.querySelector('.demo-video');
    return [v.getAttribute('src'), v.getAttribute('poster'),
            document.querySelector('.demo-toggle').textContent]; }"""


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("width,shape", [(1280, "wide"), (390, "tall")])
def test_the_demo_matches_screen_and_theme_and_waits_to_be_seen(browser, site, width, shape, theme):
    page, errors = open_page(browser, site, "/", width)
    try:
        page.evaluate(f"document.documentElement.dataset.theme='{theme}'")
        page.wait_for_timeout(300)
        source, poster, _ = page.evaluate(DEMO)
        assert source is None  # nothing downloads while it only peeks over the film
        assert poster.startswith(f"/static/demo/{shape}-{theme}.webp?v=")
        page.locator(".demo-video").evaluate("el => el.scrollIntoView({block: 'center'})")
        page.wait_for_timeout(500)
        assert page.evaluate(DEMO)[0].startswith(f"/static/demo/{shape}-{theme}.mp4?v=")
        assert errors == []
    finally:
        page.close()


def test_the_demo_stays_still_with_reduced_motion_until_asked(browser, site):
    page, _ = open_page(browser, site, "/", 1280, reduced_motion="reduce")
    try:
        page.locator(".demo-video").evaluate("el => el.scrollIntoView({block: 'center'})")
        page.wait_for_timeout(400)
        assert page.evaluate(DEMO)[0] is None and page.evaluate(DEMO)[2] == "Play demo"
        page.click(".demo-toggle")
        assert page.evaluate(DEMO)[0].startswith("/static/demo/wide-light.mp4?v=")
    finally:
        page.close()


@pytest.mark.parametrize("shape", ["wide", "tall"])
@pytest.mark.parametrize("theme", ["light", "dark"])
def test_the_demo_files_are_served_and_stay_small(site, shape, theme):
    video = site.get(f"/static/demo/{shape}-{theme}.mp4")
    assert video.status_code == 200 and video.headers["content-type"] == "video/mp4"
    assert b"ftyp" in video.content[:32] and len(video.content) < 4_500_000
    assert video.content.index(b"moov") < video.content.index(b"mdat")  # plays while loading
    assert site.get(f"/static/demo/{shape}-{theme}.webp").status_code == 200


@pytest.mark.parametrize("width", [390, 1280])
def test_the_film_plays_first_and_hands_over_to_the_demo(browser, site, width):
    page, _ = open_page(browser, site, "/", width)
    try:
        page.wait_for_timeout(400)
        film = "document.querySelector('.film-video')"
        assert page.evaluate(f"{film}.getAttribute('src')") is not None  # film goes first
        assert page.evaluate(DEMO)[0] is None
        page.locator(".demo-video").evaluate("el => el.scrollIntoView({block: 'center'})")
        page.wait_for_timeout(500)
        assert page.evaluate(f"{film}.paused")  # only one thing moves
    finally:
        page.close()


def test_a_re_rendered_demo_gets_a_new_address(tmp_path):
    from aedrova_site.app import ROOT, asset_fingerprint

    static = tmp_path / "static"
    (static / "locales").mkdir(parents=True)
    (static / "demo").mkdir()
    for source in (ROOT / "static").glob("*.*"):
        if source.suffix in {".css", ".js"}:
            (static / source.name).write_bytes(source.read_bytes())
    (static / "feature-scenes.css").write_text("fixture")
    (static / "demo/wide-light.mp4").write_bytes(b"first cut")
    first = asset_fingerprint(tmp_path)
    (static / "demo/wide-light.mp4").write_bytes(b"second cut")
    assert asset_fingerprint(tmp_path) != first


@pytest.mark.parametrize("path", ["/", "/product", "/faq"])
def test_no_bud_is_presented_as_the_builder(site, path):
    page = html(site, path)

    assert "Builder" not in re.sub(r"<script.*?</script>", "", page, flags=re.S)
    assert "I’ll build" not in page  # building belongs to the Aedrova agent


def test_the_codebase_bud_is_called_navigator(site):
    for path in ("/product", "/faq"):
        assert "Navigator, Designer, Marketing" in html(site, path)


SHOWN_TOOLS = (
    "[...document.querySelectorAll('.tool-slot')]"
    ".map(slot => slot.lastElementChild.getAttribute('src'))"
)


def test_the_headline_carries_real_tool_icons_and_says_what_is_planned(site):
    page = html(site)

    names = re.search(r'<h1 id="hero-heading" data-tools="([a-z,]+)"', page)[1].split(",")
    assert len(names) == len(set(names)) == 24
    marks = "openai anthropic gemini grok qwen zai deepseek moonshot mistral minimax"
    assert set(marks.split()) <= set(names)
    for name in names:
        tile = site.get(f"/static/tools/{name}.svg")
        assert tile.status_code == 200 and "<script" not in tile.text, name
        assert "<filter" not in tile.text, name  # blur filters make the icon soft
    assert page.count('class="tool-slot" aria-hidden="true"') == 3
    assert "Google Drive, Calendar, Analytics and PostHog are planned." in page


AI_PROVIDERS = "openai anthropic gemini grok qwen zai deepseek moonshot mistral minimax".split()


def test_the_headline_leads_with_ai_providers_and_mixes_in_connections(site):
    page = html(site)
    names = re.search(r'<h1 id="hero-heading" data-tools="([a-z,]+)"', page)[1].split(",")
    assert "instagram" not in names and "tiktok" not in names
    # The three icons on first load are providers, and match the start of the cycle.
    shown = re.findall(
        r'class="tool-slot" aria-hidden="true">'
        r'<img class="first" src="/static/tools/([a-z]+)\.svg"',
        page,
    )
    assert shown == names[:3] and set(shown) <= set(AI_PROVIDERS)
    # Every provider appears before the connections take over, with a connection
    # arriving after every two or three providers.
    last = max(names.index(name) for name in AI_PROVIDERS)
    runs, run = [], 0
    for name in names[: last + 1]:
        if name in AI_PROVIDERS:
            run += 1
        else:
            runs.append(run)
            run = 0
    runs.append(run)
    assert all(2 <= length <= 3 for length in runs), runs


@pytest.mark.parametrize("width", [320, 390, 768, 1440])
def test_the_headline_breaks_only_where_it_should(browser, site, width):
    page, errors = open_page(browser, site, "/", width)
    try:
        page.wait_for_timeout(1200)
        lines = page.evaluate(
            """[...document.querySelectorAll('.hero-line')].map(line => ({
                rows: Math.round(line.offsetHeight / parseFloat(getComputedStyle(line).lineHeight)),
                inside: line.scrollWidth <= line.clientWidth + 1}))"""
        )
        first = 2 if width <= 700 else 1  # a phone gives "working" its own line
        assert lines == [{"rows": first, "inside": True}, {"rows": 1, "inside": True}]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert not errors
    finally:
        page.close()


def test_the_icons_trade_places_one_at_a_time_and_hold_when_paused(browser, site):
    page, errors = open_page(browser, site, "/", 1280)
    try:
        page.wait_for_timeout(300)
        first = page.evaluate(SHOWN_TOOLS)
        page.wait_for_timeout(3000)
        second = page.evaluate(SHOWN_TOOLS)
        assert sum(a != b for a, b in zip(first, second, strict=True)) == 1
        page.wait_for_timeout(4000)
        later = page.evaluate(SHOWN_TOOLS)
        assert len(set(later)) == 3  # never the same tool twice at once
        assert page.evaluate("document.querySelectorAll('.tool-slot img').length") <= 4
        page.locator(".film-toggle").click()
        page.wait_for_timeout(600)
        held = page.evaluate(SHOWN_TOOLS)
        page.wait_for_timeout(2000)
        assert page.evaluate(SHOWN_TOOLS) == held
        assert not errors
    finally:
        page.close()


def test_the_icons_hold_still_with_reduced_motion(browser, site):
    page, _ = open_page(browser, site, "/", 1280, reduced_motion="reduce")
    try:
        page.wait_for_timeout(300)
        first = page.evaluate(SHOWN_TOOLS)
        page.wait_for_timeout(2500)
        assert page.evaluate(SHOWN_TOOLS) == first
    finally:
        page.close()


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_the_page_pops_into_place_when_it_opens(browser, site, motion):
    page, errors = open_page(browser, site, "/", 1280, reduced_motion=motion)
    try:
        names = page.evaluate("document.getAnimations().map(a => a.animationName)")
        opening = {"hero-arrive", "hero-lift", "tool-room", "tool-arrive"}
        if motion == "reduce":
            assert opening.isdisjoint(names)  # site.css stops every animation
        else:
            assert opening <= set(names)
            delays = page.evaluate(
                """[...document.querySelectorAll('.tool-slot img')]
                    .map(image => getComputedStyle(image).animationDelay)"""
            )
            assert delays == ["1.05s", "1.19s", "1.33s"]  # one after another
        page.wait_for_timeout(2200)
        settled = page.evaluate(
            """[...document.querySelectorAll(
                    '.hero-copy > *, .hero-line, .hero-product, .tool-slot img')]
                .every(el => getComputedStyle(el).opacity === '1'
                    && ['none', 'blur(0px)'].includes(getComputedStyle(el).filter))"""
        )
        assert settled
        assert page.evaluate("document.querySelector('.tool-slot').offsetWidth") > 20
        assert not errors
    finally:
        page.close()


@pytest.mark.parametrize(
    "path", ["/", "/plans", "/product", "/faq", "/team", "/support", "/waitlist"]
)
def test_no_button_is_a_pill(browser, site, path):
    page, _ = open_page(browser, site, path, 1280)
    try:
        pills = page.evaluate(
            """() => [...document.querySelectorAll(
                    'a, button, input[type=submit], .billing-switch')]
                .filter(el => { const box = el.getBoundingClientRect(), s = getComputedStyle(el);
                    const filled = s.backgroundColor !== 'rgba(0, 0, 0, 0)'
                        || parseFloat(s.borderTopWidth) > 0;
                    const corners = ['TopLeft', 'TopRight', 'BottomRight', 'BottomLeft']
                        .map(c => parseFloat(s['border' + c + 'Radius']));
                    return filled && box.width > box.height * 1.4
                        && corners.every(r => r >= box.height / 2 - 1); })
                .map(el => [el.tagName, el.className, el.textContent.trim().slice(0, 24)]
                    .join(' '))"""
        )
        assert pills == []
        shape = page.evaluate(
            """() => [...document.querySelectorAll('.button')]
                .map(el => getComputedStyle(el).borderRadius)"""
        )
        assert set(shape) <= {"18px 18px 18px 5px"}
    finally:
        page.close()


@pytest.mark.parametrize("width,height", [(1024, 640), (1280, 720), (1366, 657), (1440, 780)])
def test_a_short_window_still_shows_the_app(browser, site, width, height):
    page, _ = open_page(browser, site, "/", width)
    try:
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_timeout(1700)
        found = page.evaluate(
            """() => { const r = s => document.querySelector(s).getBoundingClientRect();
                const notice = r('.storage-notice');
                const clear = ['.hero-cta', '.hero-meta'].every(s => r(s).bottom <= notice.top);
                return {showing: innerHeight - r('.hero-product').top,
                        under: r('.hero-product').top - r('.hero-meta').bottom,
                        header: r('#hero-heading').top - r('.nav').bottom, clear,
                        noticeHeight: notice.height}; }"""
        )
        assert found["showing"] >= 120, found
        assert found["under"] >= 8 and found["header"] >= 0, found
        assert found["clear"], found  # the first-visit notice leaves the button and note alone
        assert found["noticeHeight"] <= 110, found  # a low bar here, not a tall card
    finally:
        page.close()


@pytest.mark.parametrize("width", [320, 390, 768, 1440, 2560])
def test_the_subtitle_breaks_only_between_sentences(browser, site, width):
    page, _ = open_page(browser, site, "/", width)
    try:
        page.wait_for_timeout(1500)
        rows = page.evaluate(
            """[...document.querySelectorAll('.hero-lede > span')].map(span =>
                Math.round(span.offsetHeight / parseFloat(getComputedStyle(span).lineHeight)))"""
        )
        assert rows == [1, 1, 1] if width >= 375 else max(rows) <= 2
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    finally:
        page.close()


@pytest.mark.parametrize("width,height", [(844, 390), (667, 375)])
def test_a_phone_held_sideways_keeps_the_button_clear(browser, site, width, height):
    page, _ = open_page(browser, site, "/", width)
    try:
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_timeout(1700)
        found = page.evaluate(
            """() => { const r = s => document.querySelector(s).getBoundingClientRect();
                return {button: r('.hero-cta').bottom, notice: r('.storage-notice').top,
                        title: r('#hero-heading').top,
                        clear: document.querySelector('.nav').classList.contains('nav-over-film'),
                        fits: document.documentElement.scrollWidth <= innerWidth}; }"""
        )
        assert found["button"] <= found["notice"], found
        assert found["title"] > 64 and found["clear"] and found["fits"], found
    finally:
        page.close()


@pytest.mark.parametrize("width,height", [(1024, 600), (1280, 650), (1280, 720), (1366, 650)])
def test_the_whole_demo_fits_on_a_small_laptop(browser, site, width, height):
    page, _ = open_page(browser, site, "/", width)
    try:
        page.set_viewport_size({"width": width, "height": height})
        page.wait_for_timeout(1700)
        page.evaluate("document.querySelector('.demo-video').scrollIntoView({block: 'center'})")
        page.wait_for_timeout(400)
        found = page.evaluate(
            """() => { const v = document.querySelector('.demo-video').getBoundingClientRect();
                const nav = document.querySelector('.nav').getBoundingClientRect();
                return {tall: v.height, room: innerHeight - nav.bottom, left: v.left,
                        right: document.documentElement.clientWidth - v.right}; }"""
        )
        assert found["tall"] <= found["room"], found  # never taller than what you can see
        assert min(found["left"], found["right"]) >= width * 0.06, found
        assert abs(found["left"] - found["right"]) <= 2, found
    finally:
        page.close()


@pytest.mark.parametrize("width", [320, 390, 430])
def test_a_phone_headline_never_shifts_while_it_opens(browser, site, width):
    page, _ = open_page(browser, site, "/", width)
    try:
        page.wait_for_timeout(300)
        read = """at => {
            document.getAnimations().forEach(a => {
                // The words' own fade is held finished, so offsets are measured from one place.
                if (/^hero-/.test(a.animationName)) a.finish();
                if (/^tool-/.test(a.animationName)) { a.pause(); a.currentTime = at; } });
            return [document.querySelector('#hero-heading').offsetHeight,
                ...[...document.querySelectorAll('.tool-slot')]
                    .map(s => [s.offsetLeft, s.offsetTop, s.offsetWidth].join())]; }"""
        frames = [page.evaluate(read, at) for at in (0, 300, 600, 900, 1200, 2500)]
        assert all(frame == frames[-1] for frame in frames), frames
        assert page.evaluate(
            "[...document.querySelectorAll('.tool-slot')].every(s => s.offsetWidth > 20)"
        )
    finally:
        page.close()


SHOWN = """() => [...document.querySelectorAll('.screen')]
    .map(el => getComputedStyle(el).visibility === 'visible'
        && Number(getComputedStyle(el).opacity) > 0.9)"""


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_the_window_stays_and_follows_the_step_being_read(browser, site, motion):
    page, errors = open_page(browser, site, "/", 1280, reduced_motion=motion)
    try:
        page.wait_for_timeout(300)
        for index in (0, 1, 2, 3, 0):  # down, and back up
            page.locator(f'[data-step="{index}"]').evaluate(
                "el => el.scrollIntoView({block: 'center', behavior: 'instant'})"
            )
            page.wait_for_timeout(1200)
            assert page.evaluate(SHOWN) == [at == index for at in range(4)]
            top = page.evaluate(
                "document.querySelector('.chapter-screens').getBoundingClientRect().top"
            )
            assert 0 < top < 200  # pinned under the header
        assert errors == []
    finally:
        page.close()


def test_a_phone_shows_each_picture_under_its_own_words(browser, site):
    page, errors = open_page(browser, site, "/", 390)
    try:
        page.wait_for_timeout(300)
        assert page.evaluate(SHOWN) == [True] * 4
        tops = page.evaluate(
            """[0, 1, 2, 3].flatMap(i => ['step', 'screen'].map(kind => document
                .querySelector(`[data-${kind}="${i}"]`).getBoundingClientRect().top))"""
        )
        assert tops == sorted(tops)
        assert errors == []
    finally:
        page.close()


NOTES = """() => [...document.querySelectorAll('.transcript li, .note-card')]
    .filter(el => getComputedStyle(el).opacity < 1).length"""


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_meeting_notes_play_once_when_seen(browser, site, motion):
    page, errors = open_page(browser, site, "/", 1280, reduced_motion=motion)
    try:
        page.wait_for_timeout(300)
        assert (page.evaluate(NOTES) == 0) == (motion == "reduce")
        page.locator("#meetings").evaluate(
            "el => el.scrollIntoView({block: 'center', behavior: 'instant'})"
        )
        page.wait_for_timeout(4200)
        assert page.evaluate(NOTES) == 0
        assert errors == []
    finally:
        page.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_picking_a_bud_changes_who_answers(browser, site, width):
    page, errors = open_page(browser, site, "/", width)
    try:
        page.get_by_role("button", name="Research").click()
        assert page.inner_text("[data-bud-name]") == "Research"
        assert "with each source" in page.inner_text("[data-bud-reply]")
        pressed = page.locator("[data-bud-picker] button[aria-pressed=true]")
        assert pressed.count() == 1 and pressed.inner_text() == "Research"
        assert errors == []
    finally:
        page.close()


@pytest.mark.parametrize("size", [(1440, 900), (1280, 700), (2560, 1300), (1024, 640)])
def test_the_pinned_window_always_fits_under_the_header(browser, site, size):
    page, _ = open_page(browser, site, "/", size[0])
    try:
        page.set_viewport_size({"width": size[0], "height": size[1]})
        page.wait_for_timeout(300)
        for index in (0, 1, 2, 3):
            # Level with where the window pins: its box sits 76px below the top.
            page.locator(f'[data-step="{index}"]').evaluate(
                """el => scrollTo({behavior: 'instant',
                    top: el.getBoundingClientRect().top + scrollY - 76})"""
            )
            page.wait_for_timeout(1000)
            top, bottom = page.evaluate(
                """(() => { const b = document.querySelector('.screen.current')
                    .getBoundingClientRect(); return [b.top, b.bottom]; })()"""
            )
            assert top >= 52 and bottom <= size[1], (index, top, bottom)
    finally:
        page.close()


def test_the_new_illustrations_are_labelled(site):
    page = html(site)

    for label in ("Illustrated request", "Illustrated access check", "Illustrated notes"):
        assert label in page, label
    assert 'class="keycaps" aria-hidden="true"' in page
    assert 'aria-label="Compare your project with Aedrova’s copy"' in page


ILLUSTRATIONS = """() => ({
    waiting: [...document.querySelectorAll(
            '.ask-text, .ask-chips span, .access-list li, .note-card')]
        .filter(el => getComputedStyle(el).opacity < 1
            || !['none', 'inset(0px)'].includes(getComputedStyle(el).clipPath)).length,
    clock: document.querySelector('[data-clock]').textContent,
    state: document.querySelector('[data-state]').textContent,
})"""


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_each_illustration_plays_once_and_rests_finished(browser, site, motion):
    page, errors = open_page(browser, site, "/", 1280, reduced_motion=motion)
    try:
        for target in (".ask-bar", "#meetings .art", "#access .art"):
            page.locator(target).evaluate(
                "el => el.scrollIntoView({block: 'center', behavior: 'instant'})"
            )
            page.wait_for_timeout(4200)
        assert page.evaluate(ILLUSTRATIONS) == {"waiting": 0, "clock": "00:12", "state": "Recorded"}
        running = "document.getAnimations().filter(a => a.playState === 'running').length"
        assert page.evaluate(running) == 0
        assert errors == []
    finally:
        page.close()


@pytest.mark.parametrize("width", [1280, 390])
def test_the_comparison_can_be_dragged_and_keyed(browser, site, width):
    page, errors = open_page(browser, site, "/", width)
    try:
        slider = page.get_by_role("slider", name="Compare your project with Aedrova’s copy")
        split = "() => document.querySelector('[data-compare]').style.getPropertyValue('--split')"
        page.locator(".step[data-step='3']").evaluate(
            "el => el.scrollIntoView({block: 'center', behavior: 'instant'})"
        )
        slider.scroll_into_view_if_needed()
        page.wait_for_timeout(1800)
        assert page.evaluate(split) == "5%"  # rests on the copy
        clear = page.evaluate(
            """() => [...document.querySelectorAll('.compare .line')]
                .filter(el => /rgba\\(.*, 0\\)|transparent/.test(
                    getComputedStyle(el).webkitTextFillColor)).length"""
        )
        assert clear == 0  # every line of code is actually painted
        slider.focus()
        page.keyboard.press("End")
        assert page.evaluate(split) == "100%"
        page.keyboard.press("Home")
        assert page.evaluate(split) == "0%"
        slider.evaluate("el => el.scrollIntoView({block: 'center', behavior: 'instant'})")
        box = slider.bounding_box()
        page.mouse.click(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
        assert 40 <= float(page.evaluate(split).rstrip("%")) <= 60
        assert errors == []
    finally:
        page.close()


def test_the_wave_is_black_and_the_lit_key_has_no_halo(browser, site):
    page, _ = open_page(browser, site, "/", 1280)
    try:
        bar, halo = page.evaluate(
            """() => [getComputedStyle(document.querySelector('.wave i')).backgroundColor,
                getComputedStyle(document.querySelector('.keycaps .key'), '::before')
                    .backgroundImage]"""
        )
        assert bar == "rgb(32, 36, 44)"  # the page's own ink
        assert halo == "none"
    finally:
        page.close()


def test_the_keys_keep_pressing_in_order_while_in_view(browser, site):
    page, errors = open_page(browser, site, "/", 1280)
    try:
        page.evaluate(
            """() => { window.order = [];
                document.querySelectorAll('.keycaps .key').forEach((key, i) =>
                    new MutationObserver(() => {
                        if (key.classList.contains('lit')) order.push(i); })
                        .observe(key, {attributes: true})); }"""
        )
        page.locator(".keycaps").evaluate(
            "el => el.scrollIntoView({block: 'center', behavior: 'instant'})"
        )
        page.wait_for_timeout(5600)
        assert page.evaluate("order")[:4] == [0, 1, 0, 1]  # first key, then second, again
        page.evaluate("window.scrollTo({top: 0, behavior: 'instant'})")
        page.wait_for_timeout(1500)
        page.evaluate("window.order.length = 0")
        page.wait_for_timeout(3000)
        assert page.evaluate("order") == []  # nothing runs while out of view
        assert errors == []
    finally:
        page.close()


SHARED_LOOK_PAGES = [
    "/plans",
    "/product",
    "/team",
    "/about",
    "/faq",
    "/support",
    "/enterprise",
    "/download",
    "/waitlist",
    "/onboarding",
    "/account",
]


@pytest.mark.parametrize("path", SHARED_LOOK_PAGES)
def test_every_page_ends_in_the_same_wash_and_stands_on_white(site, path):
    page = html(site, path)

    assert re.search(r'<footer id="footer" class="trust-footer[^"]*page-end', page)
    assert "band-dark" not in page
    assert "/static/look.css" in page


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("path", SHARED_LOOK_PAGES)
def test_pages_share_one_canvas_and_a_footer_that_fades_in(browser, site, path, theme):
    page, errors = open_page(browser, site, path, 1280)
    try:
        page.evaluate(f"document.documentElement.dataset.theme='{theme}'")
        page.wait_for_timeout(200)
        canvas, footer, fade = page.evaluate(
            """() => [getComputedStyle(document.body).backgroundColor,
                getComputedStyle(document.querySelector('.trust-footer')).backgroundColor,
                getComputedStyle(document.querySelector('.trust-footer'), '::before').maskImage]"""
        )
        want = "rgb(255, 255, 255)" if theme == "light" else "rgb(11, 14, 21)"
        assert canvas == footer == want  # no step between the page and its footer
        if path == "/plans":  # its closing section carries the wash down instead
            assert fade == "none" and page.locator(".ending").count() == 1
        else:
            assert "linear-gradient" in fade  # the wash rises out of the page
        assert errors == []
    finally:
        page.close()


@pytest.mark.parametrize(
    "path, card",
    [
        ("/plans", ".plan"),
        ("/waitlist", ".account-panel"),
        ("/onboarding", ".wizard"),
        ("/team", ".team-member"),
    ],
)
def test_cards_are_soft_fields_not_outlined_boxes(browser, site, path, card):
    page, _ = open_page(browser, site, path, 1280)
    try:
        radius, border = page.evaluate(
            """(sel) => { const s = getComputedStyle(document.querySelector(sel));
                return [s.borderTopLeftRadius, s.borderTopWidth]; }""",
            card,
        )
        assert radius == "24px" and border == "0px"
    finally:
        page.close()


SCREENS = [(1512, 982), (1440, 900), (1366, 1000), (1600, 1050), (1280, 720)]


@pytest.mark.parametrize("size", SCREENS)
def test_the_film_reaches_the_bottom_of_the_first_screen(browser, site, size):
    width, height = size
    page, _ = open_page(browser, site, "/", width, height)
    try:
        page.wait_for_timeout(300)
        bottom = page.evaluate(
            "document.querySelector('.hero-film').getBoundingClientRect().bottom"
        )
        assert bottom >= height  # no strip of white under the film
    finally:
        page.close()


@pytest.mark.parametrize("path", ["/", "/plans", "/faq", "/waitlist", "/missing-page"])
def test_a_dark_system_setting_never_turns_the_site_dark(browser, site, path):
    page, _ = open_page(browser, site, path, 1280, color_scheme="dark")
    try:
        page.wait_for_timeout(300)
        canvas, scheme = page.evaluate(
            """() => [getComputedStyle(document.body).backgroundColor,
                getComputedStyle(document.documentElement).colorScheme]"""
        )
        assert "dark" not in scheme
        assert sum(int(v) for v in re.findall(r"\d+", canvas)[:3]) > 600  # near white
    finally:
        page.close()


def test_the_site_only_goes_dark_when_the_visitor_says_so(browser, site):
    page, _ = open_page(browser, site, "/", 1280, color_scheme="dark")
    try:
        assert page.evaluate("document.documentElement.dataset.theme") == "light"
        page.locator(".theme-toggle").first.click()
        assert page.evaluate("document.documentElement.dataset.theme") == "dark"
    finally:
        page.close()


def test_no_page_or_script_follows_the_system_theme():
    root = Path(__file__).parent.parent / "aedrova_site"
    offenders = [
        str(path.relative_to(root))
        for path in (
            *root.glob("static/*.js"),
            *root.glob("static/*.css"),
            *root.glob("*.py"),
            *root.glob("templates/*.html"),
        )
        if "prefers-color-scheme" in path.read_text(encoding="utf-8", errors="ignore")
    ]
    assert offenders == []


PHONE_TARGETS = """() => [...document.querySelectorAll(
        '.billing-switch a, .policy-index a, .wordmark, .footer-email, .footer-bottom a, '
        + 'header a, footer a.secondary, footer nav a, .secondary')]
    .filter(el => { const b = el.getBoundingClientRect();
        return b.width > 1 && b.height > 1 && !el.closest('[hidden]')
            && !el.classList.contains('skip'); })
    .filter(el => el.getBoundingClientRect().height < 43.5)
    .map(el => el.className + ' ' + el.textContent.trim().slice(0, 24))"""


@pytest.mark.parametrize(
    "path", ["/", "/plans", "/product", "/privacy", "/support", "/missing-page"]
)
@pytest.mark.parametrize("width", [360, 390])
def test_every_link_in_the_chrome_is_a_full_size_target_on_a_phone(browser, site, path, width):
    page, _ = open_page(browser, site, path, width, has_touch=True)
    try:
        page.wait_for_timeout(500)
        assert page.evaluate(PHONE_TARGETS) == []
    finally:
        page.close()


@pytest.mark.parametrize("width", [320, 360, 390, 430])
def test_the_comparison_code_never_wraps_or_clips_on_a_phone(browser, site, width):
    page, _ = open_page(browser, site, "/", width, has_touch=True)
    try:
        bad = page.evaluate(
            """() => [...document.querySelectorAll('.compare .line')]
                .filter(el => el.getBoundingClientRect().height > 30
                    || el.scrollWidth > el.clientWidth + 1).map(el => el.textContent.trim())"""
        )
        tabs = page.evaluate(
            """() => [...document.querySelectorAll('.review-files span')].filter(el => {
                const box = el.closest('.review-files').getBoundingClientRect();
                const b = el.getBoundingClientRect();
                return b.width > 0
                    && (b.right > box.right + 1 || el.scrollWidth > el.clientWidth + 1);
            }).map(el => el.textContent)"""
        )
        assert bad == [] and tabs == []
    finally:
        page.close()


@pytest.mark.parametrize("width", [360, 390, 430, 1280])
def test_the_keys_never_touch_the_closing_headline(browser, site, width):
    page, _ = open_page(browser, site, "/", width, has_touch=width < 700)
    try:
        gap = page.evaluate(
            """() => { const k = document.querySelector('.keycaps').getBoundingClientRect();
                const h = document.querySelector('#cta-heading').getBoundingClientRect();
                const overlapX = k.left < h.right && k.right > h.left;
                return overlapX ? h.top - k.bottom : 999; }"""
        )
        assert gap >= 8
    finally:
        page.close()


@pytest.mark.parametrize("motion", ["no-preference", "reduce"])
def test_bud_color_change_rises_in_order_and_respects_reduced_motion(browser, site, motion):
    page, errors = open_page(browser, site, "/", 1280, reduced_motion=motion)
    try:
        page.get_by_role("button", name="Mint", exact=True).wait_for()
        # Pause new animations at creation so runner speed cannot finish the wave first.
        page.evaluate("""() => {
            const animate = Element.prototype.animate;
            Element.prototype.animate = function(...args) {
                const animation = animate.apply(this, args);
                animation.pause();
                return animation;
            };
        }""")
        page.get_by_role("button", name="Mint", exact=True).click()
        animations = page.locator(".site-bud canvas").evaluate_all("""elements =>
            elements.map(element => element.getAnimations().map(animation => ({
                delay: animation.effect.getTiming().delay,
                duration: animation.effect.getTiming().duration,
                frames: animation.effect.getKeyframes().map(frame => ({
                    opacity: Number(frame.opacity), transform: frame.transform
                }))
            })))""")
        if motion == "reduce":
            assert animations == [[]] * 6
        else:
            assert [items[0]["delay"] for items in animations] == [0, 45, 90, 135, 180, 225]
            assert all(items[0]["duration"] == 260 for items in animations)
            for items in animations:
                assert items[0]["frames"][0] == {"opacity": 0, "transform": "translateY(24px)"}
                assert items[0]["frames"][-1] == {"opacity": 1, "transform": "translateY(0px)"}
        assert errors == []
    finally:
        page.close()


def test_model_choice_is_prominent_and_paid_allowance_is_per_seat(site):
    home = html(site)
    plans = html(site, "/plans")
    assert "Switch models. Keep the project context." in home
    assert (
        home.index("Nobody explains it twice")
        < home.index('id="model-choice"')
        < home.index('id="build-evidence"')
    )
    assert "Your team’s shared context." in home and "Your choice of AI model." in home
    assert "21 models from 10 providers" in home
    assert "OpenAI, Anthropic, Google, xAI and DeepSeek" in home
    product = html(site, "/product")
    assert 'id="model-choice"' in product and "Claude Haiku 5.5" in product
    assert "Gemini 4 Carbon" in product and "Qwen4 Max" in product
    comparison = html(site, "/alternatives/slack-and-teams")
    assert "21 models from 10 providers" in comparison
    assert "Aedrova Auto picks a model" in comparison
    assert "4 models</strong> from Anthropic" in comparison
    assert "3 each</strong> from OpenAI" in comparison
    assert "up to 21 models" in comparison
    assert "/alternatives/slack-and-teams#model-choice" in html(site, "/faq")
    assert "Astra and Fable" not in home
    assert "Astra and Fable" not in plans
    assert "Double Pro’s AI usage per seat" in plans
    assert "$2 in AI usage" not in plans
    assert "Aedrova Auto</li>" in plans


@pytest.mark.parametrize("width", [320, 390, 1280])
def test_model_demo_keeps_the_request_and_changes_the_model(browser, site, width):
    page, errors = open_page(browser, site, "/", width, reduced_motion="reduce")
    try:
        page.locator("#model-choice").evaluate(
            "el=>el.scrollIntoView({block:'center',behavior:'instant'})"
        )
        demo = page.locator(".model-demo")
        demo.locator("p").filter(has_text="invite step").wait_for(state="visible", timeout=4000)
        assert "18 more" in demo.locator(".more-models").inner_text()
        assert demo.locator(".model-message img").get_attribute("src") == "/static/brand.png"
        prompt = demo.locator("p").inner_text()
        assert "invite step" in prompt
        for name in ("GPT-6.2 Sol", "Claude Opus 5.5", "Gemini 4 Carbon", "Aedrova Auto"):
            demo.locator("label").filter(has_text=name).click(timeout=4000)
            assert demo.locator("output").inner_text() == name
            assert demo.locator("p").inner_text() == prompt
        assert demo.evaluate("el=>el.scrollWidth<=el.clientWidth")
        assert not errors
    finally:
        page.close()


@pytest.mark.parametrize("path", ["/waitlist", "/support", "/"])
def test_only_bud_pages_load_the_animation_assets(browser, site, path):
    page, errors = open_page(browser, site, path, 390, reduced_motion="reduce")
    try:
        if path == "/":
            page.locator(".site-bud canvas").first.wait_for(state="attached")
        images = page.evaluate("""performance.getEntriesByType('resource')
            .filter(r=>/buds-(variants|atlas)\\./.test(r.name)).map(r=>[r.name,r.decodedBodySize])""")
        if path == "/":
            assert any("variants.webp" in name for name, _ in images)
            assert sum(size for _, size in images) < 3_000_000
        else:
            assert not images
        assert not errors
    finally:
        page.close()


def test_catalog_preview_matches_reviewed_inventory(site):
    from aedrova_site.openrouter import MODELS

    count = len(MODELS)
    providers = len({row["vendor"] for row in MODELS.values()})
    for path in ("/", "/product", "/alternatives/slack-and-teams"):
        assert f"{count} models from {providers} providers" in html(site, path)
