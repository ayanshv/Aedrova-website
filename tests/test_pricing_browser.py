"""Pricing interactions preserve waitlist gates and per-seat rates."""

from pathlib import Path

from playwright.sync_api import expect
from test_checkout_flow import client  # noqa: F401
from test_preparation_browser import ui  # noqa: F401


def test_billing_toggle_prices_icons_and_responsive_layout(ui):  # noqa: F811
    page, _, _, _ = ui
    page.set_viewport_size({"width": 1440, "height": 1080})
    page.goto("https://aedrova.test/plans")
    page.get_by_role("button", name="Essential only", exact=True).click()
    pro = page.locator(".plan").filter(has=page.get_by_role("heading", name="Pro", exact=True))
    team = page.locator(".plan").filter(has=page.get_by_role("heading", name="Teams", exact=True))
    annual = page.locator('[data-billing-choice="annual"]')
    monthly = page.locator('[data-billing-choice="monthly"]')
    expect(annual).to_have_attribute("aria-current", "true")
    expect(pro.locator(".regular-amount:visible")).to_have_text("$12")
    expect(team.locator(".regular-amount:visible")).to_have_text("$24")
    expect(pro.locator("a.button")).to_have_attribute("href", "/signup?plan=pro_annual")
    monthly.click()
    expect(monthly).to_have_attribute("aria-current", "true")
    page.reload()
    expect(monthly).to_have_attribute("aria-current", "true")
    expect(pro.locator(".price > [data-price-interval]:visible")).to_contain_text("$15")
    expect(team.locator(".price > [data-price-interval]:visible")).to_contain_text("$30")
    remove_seat = page.get_by_role("button", name="Remove a seat")
    expect(remove_seat).to_be_disabled()
    page.get_by_role("button", name="Add a seat").click()
    expect(pro.locator(".regular-amount:visible")).to_have_text("$15")
    expect(team.locator(".regular-amount:visible")).to_have_text("$30")
    annual.focus()
    page.keyboard.press("Enter")
    expect(annual).to_have_attribute("aria-current", "true")
    expect(pro.locator("a.button")).to_have_attribute("href", "/signup?plan=pro_annual&seats=2")
    expect(team.locator("a.button")).to_have_attribute("href", "/signup?plan=power_annual&seats=2")
    remove_seat.click()
    expect(remove_seat).to_be_disabled()
    expect(pro.locator(".regular-amount:visible")).to_have_text("$12")
    expect(team.locator(".regular-amount:visible")).to_have_text("$24")
    expect(pro.locator(".annual-equivalent")).to_have_text(
        "$144 per seat, billed annually"
    )
    expect(team.locator(".annual-equivalent")).to_have_text(
        "$288 per seat, billed annually"
    )
    expect(page.get_by_role("link", name="Let’s Talk ↗")).to_have_attribute("href", "/enterprise")
    expect(pro.locator(".price > [data-price-interval]:visible")).not_to_contain_text("$15")
    expect(pro.locator("a.button")).to_have_attribute("href", "/signup?plan=pro_annual")
    expect(team.locator("a.button")).to_have_attribute("href", "/signup?plan=power_annual")
    buttons = page.locator(".plans .button").evaluate_all(
        "els=>els.map(e=>e.getBoundingClientRect().top)"
    )
    assert max(buttons) - min(buttons) < 2
    output = Path("work/pricing-oct20")
    output.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(output / "annual-desktop.png"), full_page=True)
    page.reload()
    expect(annual).to_have_attribute("aria-current", "true")
    page.locator('[data-billing-choice="monthly"]').click()
    expect(pro.locator(".price > [data-price-interval]:visible")).to_contain_text("$15")
    for width in (390, 768):
        page.set_viewport_size({"width": width, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.set_viewport_size({"width": 390, "height": 844})
    page.screenshot(path=str(output / "monthly-mobile.png"), full_page=True)



def test_seat_count_calculates_only_in_checkout_summary(ui):  # noqa: F811
    page, _, _, _ = ui
    page.goto("https://aedrova.test/account?plan=power_annual&seats=3")
    expect(page.locator("#order-price")).to_contain_text("$288/year per seat")
    expect(page.locator("#order-seats")).to_have_value("3")
    expect(page.locator("#order-total")).to_have_text("$864 / year before tax")
    expect(page.locator("#checkout")).to_be_disabled()


def test_enterprise_recommendation_highlights_at_ten_seats(ui):  # noqa: F811
    page, _, _, _ = ui
    page.goto("https://aedrova.test/plans")
    page.get_by_role("button", name="Essential only", exact=True).click()
    enterprise = page.locator("[data-enterprise-plan]")
    recommendation = enterprise.get_by_text("Recommended for teams with 10+ seats")
    add_seat = page.get_by_role("button", name="Add a seat")
    remove_seat = page.get_by_role("button", name="Remove a seat")

    expect(recommendation).to_be_visible()
    for _ in range(8):
        add_seat.click()
    expect(page.locator("[data-seat-count]")).to_have_text("9 seats")
    expect(enterprise).to_have_css("outline-style", "none")
    add_seat.click()
    expect(enterprise).to_have_css("outline-style", "solid")
    expect(recommendation).to_have_css("font-weight", "700")
    add_seat.click()
    expect(enterprise).to_have_css("outline-style", "solid")
    remove_seat.click()
    remove_seat.click()
    expect(enterprise).to_have_css("outline-style", "none")
