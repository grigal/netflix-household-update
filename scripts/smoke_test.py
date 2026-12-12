"""Smoke test run inside the built image before it is pushed.

    docker run --rm -i <image> python - < scripts/smoke_test.py

Checks that the app imports, that Chromium launches with the app's own launch
flags, and that the page summary logged on a missing button still works.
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


async def run() -> None:
    browser = NetflixBrowserAutomation(
        Settings(netflix_user="smoke@example.com", netflix_pass="x", _env_file=None)
    )
    await browser.initialize()
    try:
        page = await browser.context.new_page()
        await page.set_content(PAGE)
        summary = await page.evaluate(_PAGE_SUMMARY_JS)
    finally:
        await browser.cleanup()

    assert summary["title"] == "Confirm household", summary
    assert "set-primary-location-action" in summary["data_uia"], summary
    assert "should-not-be-logged" not in str(summary), summary
    print("smoke test passed:", summary["buttons"])


asyncio.run(run())
