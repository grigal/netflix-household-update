"""Smoke test run inside the built image before it is pushed.

    docker run --rm -i <image> python - < scripts/smoke_test.py

Checks that the app imports, that Chromium launches with the app's own launch
flags, that the page summary logged on a missing button still works, and that
temporary access codes are read from Netflix's travel verification page.
"""

import asyncio

from src import main  # noqa: F401  (import check for the whole app)
from src.browser import _PAGE_SUMMARY_JS, NetflixBrowserAutomation
from src.config import Settings

PAGE = """
<html><head><title>Confirm household</title></head><body>
  <h1>Update your Netflix Household</h1>
  <button data-uia="set-primary-location-action">Confirm</button>
  <input name="code" type="text" value="should-not-be-logged">
</body></html>
"""

# Trimmed copy of https://www.netflix.com/account/update-primary-location (Dec 2026)
HOUSEHOLD_PAGE = """
<html><body><div data-uia="update-household-confirm">
  <h1 data-uia="update-household-confirm-heading">Finish updating the Netflix Household for this account</h1>
  <div data-uia="update-household-confirm-requested-by">Requested by Monika at 22:22 GMT+2</div>
  <button data-uia="update-household-confirm-cta" onclick="document.title='clicked'">Confirm Update</button>
</div></body></html>
"""

# Trimmed copy of https://www.netflix.com/account/travel/verify as saved from a browser
TRAVEL_PAGE = """
<html><body><div data-uia="travel-verification" class="travel-verification-container">
  <div class="title">Use this code to watch on your device</div>
  <div class="subtitle">Enter this code on the requesting device for temporary access.</div>
  <div data-uia="travel-verification-otp" class="challenge-code">3774</div>
  <div class="expiration">This code expires after 15 minutes.</div>
</div></body></html>
"""


async def run() -> None:
    browser = NetflixBrowserAutomation(
        Settings(netflix_user="smoke@example.com", netflix_pass="x", _env_file=None)
    )
    await browser.initialize()
    try:
        page = await browser.context.new_page()
        await page.set_content(PAGE)
        summary = await page.evaluate(_PAGE_SUMMARY_JS)

        clicked = {}
        for name, html in [
            ("current", HOUSEHOLD_PAGE),
            ("old", HOUSEHOLD_PAGE.replace("update-household-confirm-cta", "set-primary-location-action")),
        ]:
            await page.set_content(html)
            clicked[name] = await browser._click_confirmation_button(page) and await page.title() == "clicked"

        await page.set_content(TRAVEL_PAGE)
        code = await browser._read_travel_code(page)

        # Fallback when Netflix renames the code element
        await page.set_content(TRAVEL_PAGE.replace("travel-verification-otp", "renamed"))
        fallback_code = await browser._read_travel_code(page)
    finally:
        await browser.cleanup()

    assert summary["title"] == "Confirm household", summary
    assert "set-primary-location-action" in summary["data_uia"], summary
    assert "should-not-be-logged" not in str(summary), summary
    assert clicked == {"current": True, "old": True}, clicked
    assert code == "3774", code
    assert fallback_code == "3774", fallback_code
    print("smoke test passed:", summary["buttons"], "household button clicked, travel code read")


asyncio.run(run())
