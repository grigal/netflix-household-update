"""Browser automation using Playwright."""

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional
from urllib.parse import urlsplit

import structlog
from playwright.async_api import Browser, BrowserContext, Page, Playwright, async_playwright
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from .config import Settings
from .parsers import redact_url

logger = structlog.get_logger(__name__)

# Collects only what is needed to see why the confirmation button was not found.
# Input values are never read, so no credentials or codes end up in the log.
_PAGE_SUMMARY_JS = """
() => {
    const visible = el => !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
    const label = el => (el.innerText || el.getAttribute('aria-label') || '')
        .replace(/\\s+/g, ' ').trim().slice(0, 80);
    const all = sel => [...document.querySelectorAll(sel)].filter(visible);
    return {
        title: document.title,
        headings: all('h1, h2, h3').map(label).filter(Boolean).slice(0, 10),
        buttons: all('button, [role="button"], input[type="submit"]').slice(0, 20).map(el => ({
            text: el.tagName === 'INPUT' ? el.getAttribute('value') : label(el),
            data_uia: el.getAttribute('data-uia'),
            disabled: !!el.disabled,
        })),
        inputs: all('input:not([type="hidden"]), select, textarea').slice(0, 10).map(el => ({
            name: el.getAttribute('name'),
            type: el.getAttribute('type'),
            data_uia: el.getAttribute('data-uia'),
        })),
        data_uia: [...new Set(all('[data-uia]').map(el => el.getAttribute('data-uia')))].slice(0, 40),
        text: (document.body ? document.body.innerText : '').replace(/\\s+/g, ' ').trim().slice(0, 600),
    };
}
"""


_CODE_RE = re.compile(r"\d{4,8}")


@dataclass(frozen=True)
class TravelCodeResult:
    """Outcome of opening a temporary access code link."""

    code: Optional[str] = None
    error: Optional[str] = None  # link_expired, login_failed, code_not_found, browser_error


class NetflixBrowserAutomation:
    """Handles Netflix website automation using Playwright."""

    def __init__(self, settings: Settings):
        """Initialize browser automation.

        Args:
            settings: Application settings
        """
        self.settings = settings
        self.playwright: Optional[Playwright] = None
        self.browser: Optional[Browser] = None
        self.context: Optional[BrowserContext] = None

    async def initialize(self) -> None:
        """Initialize Playwright and browser."""
        try:
            logger.info("initializing_playwright")
            self.playwright = await async_playwright().start()

            # Launch browser in headless mode with stability fixes for Windows
            self.browser = await self.playwright.chromium.launch(
                headless=True,
                args=[
                    "--no-sandbox",
                    "--disable-gpu",
                    "--disable-dev-shm-usage",  # Fix shared memory issues
                    "--disable-setuid-sandbox",
                    "--disable-software-rasterizer",
                    "--single-process",  # Prevent multi-process crashes on Windows
                ],
            )

            # Create browser context
            self.context = await self.browser.new_context(
                viewport={"width": 1920, "height": 1080},
                user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            )

            logger.info("playwright_initialized")

        except Exception as e:
            logger.error("playwright_initialization_failed", error=str(e), exc_info=True)
            raise

    async def cleanup(self) -> None:
        """Clean up browser resources."""
        try:
            if self.context:
                await self.context.close()
            if self.browser:
                await self.browser.close()
            if self.playwright:
                await self.playwright.stop()
            logger.info("playwright_cleaned_up")
        except Exception as e:
            logger.warning("playwright_cleanup_error", error=str(e))

    @retry(
        retry=retry_if_exception_type(Exception),
        stop=stop_after_attempt(3),
        wait=wait_exponential(multiplier=1, min=2, max=10),
        reraise=True,
    )
    async def process_verification_link(self, url: str) -> bool:
        """Process Netflix household verification link.

        Args:
            url: Verification URL from email

        Returns:
            True if successful, False otherwise
        """
        import time

        if not self.context:
            raise RuntimeError("Browser not initialized")

        page: Optional[Page] = None
        step_start = time.time()

        try:
            logger.info("processing_verification_link", url=redact_url(url))

            page = await self.context.new_page()
            if await self._open_link(page, url):
                return False

            # Click the confirmation button
            success = await self._click_confirmation_button(page)

            # Log only total browser verification time
            total_time = time.time() - step_start
            logger.info(
                "browser_verification_completed",
                url=redact_url(url),
                duration_seconds=round(total_time, 2),
                success=success
            )

            return success

        except Exception as e:
            logger.error(
                "verification_link_processing_failed",
                url=redact_url(url),
                error=str(e),
                exc_info=True,
            )
            return False

        finally:
            if page:
                await page.close()

    async def get_travel_code(self, url: str) -> TravelCodeResult:
        """Open a temporary access code link and read the code it shows.

        Args:
            url: "Get Code" URL from the access code email

        Returns:
            TravelCodeResult with the code, or with the reason it couldn't be read
        """
        if not self.context:
            raise RuntimeError("Browser not initialized")

        page: Optional[Page] = None

        try:
            logger.info("fetching_travel_code", url=redact_url(url))

            page = await self.context.new_page()
            failure = await self._open_link(page, url)
            if failure:
                return TravelCodeResult(error=failure)

            code = await self._read_travel_code(page)
            if code:
                # The code itself goes to Slack only, never to the log
                logger.info("travel_code_found")
                return TravelCodeResult(code=code)

            logger.error("travel_code_not_found", url=redact_url(page.url))
            await self._log_page_summary(
                page,
                event="travel_code_page_summary",
                expected_selector=self.settings.travel_code_selector,
            )
            await self._save_debug_diagnostics(page, "travel_code_not_found")
            return TravelCodeResult(error="code_not_found")

        except Exception as e:
            logger.error(
                "travel_code_fetch_failed",
                url=redact_url(url),
                error=str(e),
                exc_info=True,
            )
            return TravelCodeResult(error="browser_error")

        finally:
            if page:
                await page.close()

    async def _open_link(self, page: Page, url: str) -> Optional[str]:
        """Open a Netflix email link, logging in first if Netflix asks for it.

        Args:
            page: Playwright page
            url: Link from the email

        Returns:
            None when the link's page is showing, otherwise the reason it isn't
            ("link_expired" or "login_failed")
        """
        await page.goto(url, wait_until="networkidle", timeout=30000)
        logger.debug("page_loaded", url=redact_url(page.url))

        # Check if link is expired (before login)
        if await self._is_link_expired(page):
            return "link_expired"

        if await self._is_login_page(page):
            logger.info("login_required")
            if not await self._login_to_netflix(page):
                logger.error("login_failed")
                return "login_failed"

            # Wait for redirect after login - need to wait for URL to change
            # from login page to the actual verification page
            try:
                await page.wait_for_url(lambda u: "/login" not in u, timeout=10000)
                await page.wait_for_load_state("networkidle", timeout=10000)
                logger.debug("navigated_away_from_login", url=redact_url(page.url))
            except Exception as e:
                logger.warning("redirect_wait_timeout", error=str(e), current_url=redact_url(page.url))
                # Continue anyway - might have already redirected

            # Netflix can land on /browse after login instead of going back to the link
            if urlsplit(page.url).path != urlsplit(url).path:
                logger.info("returning_to_link_after_login", landed_on=redact_url(page.url))
                await page.goto(url, wait_until="networkidle", timeout=30000)

        # Check again: works both after login AND if already authenticated
        if await self._is_link_expired(page):
            return "link_expired"

        return None

    async def _read_travel_code(self, page: Page) -> Optional[str]:
        """Read the access code from the travel verification page.

        Args:
            page: Playwright page showing the code

        Returns:
            The code, or None if it isn't on the page
        """
        try:
            element = page.locator(self.settings.travel_code_selector).first
            await element.wait_for(state="visible", timeout=10000)
            text = (await element.inner_text()).strip()
            if _CODE_RE.fullmatch(text):
                return text
            logger.warning("travel_code_unexpected_format", length=len(text))
        except Exception as e:
            logger.warning("travel_code_selector_missed", error=str(e))

        # Fallback: a standalone 4-8 digit number inside the verification panel
        try:
            panel = page.locator('[data-uia="travel-verification"]').first
            if await panel.count():
                match = re.search(r"\b\d{4,8}\b", await panel.inner_text())
                if match:
                    logger.info("travel_code_found_by_fallback")
                    return match.group(0)
        except Exception as e:
            logger.warning("travel_code_fallback_failed", error=str(e))

        return None

    async def _save_debug_diagnostics(self, page: Page, prefix: str) -> None:
        """Save screenshot and HTML for debugging unhandled errors.

        Args:
            page: Playwright page
            prefix: Filename prefix for debug files
        """
        try:
            # Save screenshot
            screenshot_path = Path("metrics") / f"debug_{prefix}.png"
            screenshot_path.parent.mkdir(exist_ok=True)
            await page.screenshot(path=str(screenshot_path))
            logger.info("screenshot_saved", path=str(screenshot_path))

            # Save HTML
            html_path = Path("metrics") / f"debug_{prefix}.html"
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(await page.content())
            logger.info("html_saved", path=str(html_path))

            # Log page text sample
            page_text = await page.locator("body").inner_text()
            logger.info("page_text_sample", text=page_text[:500])
        except Exception as e:
            logger.warning("failed_to_save_diagnostics", error=str(e))

    async def _is_login_page(self, page: Page) -> bool:
        """Check if current page is Netflix login page.

        Args:
            page: Playwright page

        Returns:
            True if login page detected
        """
        try:
            # Look for login form elements
            email_field = page.locator('input[name="userLoginId"]')
            return await email_field.count() > 0

        except Exception:
            return False

    async def _is_link_expired(self, page: Page) -> bool:
        """Check if verification link is expired or invalid.

        Args:
            page: Playwright page

        Returns:
            True if link is expired/invalid
        """
        try:
            page_text = await page.locator("body").inner_text()
            expired_phrases = [
                "link has expired",
                "link is no longer valid",
                "link has already been used",
                "request has expired",
                "unable to process your request"
            ]

            if any(phrase in page_text.lower() for phrase in expired_phrases):
                logger.warning("verification_link_expired", reason="expired_or_invalid", url=page.url)
                return True

            return False

        except Exception as e:
            logger.error("error_checking_link_expiration", error=str(e), exc_info=True)
            return False

    async def _login_to_netflix(self, page: Page) -> bool:
        """Login to Netflix account.

        Args:
            page: Playwright page

        Returns:
            True if login successful
        """
        try:
            logger.info("attempting_netflix_login")

            # Check if login form elements are actually present
            email_field = page.locator('input[name="userLoginId"]')
            password_field = page.locator('input[name="password"]')
            login_button = page.locator('button[data-uia="login-submit-button"]')

            # Wait for form elements with timeout
            try:
                await email_field.wait_for(state="visible", timeout=5000)
                await password_field.wait_for(state="visible", timeout=5000)
            except Exception as e:
                logger.error("login_form_not_found", error=str(e))
                await self._save_debug_diagnostics(page, "login_form_not_found")
                return False

            # Fill in credentials (with clicks to ensure focus)
            await email_field.click()
            await email_field.fill(self.settings.netflix_user)
            await password_field.click()
            await password_field.fill(self.settings.get_netflix_password())

            # Try multiple button selectors (Netflix may change their structure)
            button_selectors = [
                'button[data-uia="sign-in-button"]',  # Current Netflix selector (2025)
                'button[data-uia="login-submit-button"]',  # Legacy selector
                'button[type="submit"]',  # Generic submit button
                'button:has-text("Sign In")',  # Text-based selector
                '.login-button',  # Class-based selector
            ]

            login_clicked = False
            for selector in button_selectors:
                try:
                    button = page.locator(selector).first
                    await button.wait_for(state="visible", timeout=2000)
                    await button.click()
                    logger.info("login_button_clicked", selector=selector)
                    login_clicked = True
                    break
                except Exception:
                    continue

            if not login_clicked:
                logger.error("no_login_button_found", tried_selectors=button_selectors)
                await self._save_debug_diagnostics(page, "login_button_not_found")
                return False

            # Wait for navigation or error
            try:
                await page.wait_for_load_state("networkidle", timeout=10000)
                logger.info("netflix_login_successful")
                return True

            except Exception as e:
                logger.warning("login_navigation_timeout", error=str(e))
                # Check if we're still on login page (login failed)
                if await self._is_login_page(page):
                    logger.error("login_failed_still_on_login_page")
                    return False
                # If not on login page, login probably succeeded
                return True

        except Exception as e:
            logger.error("netflix_login_exception", error=str(e), exc_info=True)
            return False

    async def _click_confirmation_button(self, page: Page) -> bool:
        """Click the household location confirmation button.

        Args:
            page: Playwright page

        Returns:
            True if button clicked successfully
        """
        try:
            logger.info("searching_for_confirmation_button")

            # Build selector for confirmation button
            selector = (
                f'button[{self.settings.button_search_attr_name}='
                f'"{self.settings.button_search_attr_value}"]'
            )

            # Wait for button to appear
            button = page.locator(selector)

            # Wait up to 10 seconds for button
            await button.wait_for(state="visible", timeout=10000)

            # Click the button
            await button.click()

            logger.info("confirmation_button_clicked")

            return True

        except Exception as e:
            logger.error(
                "confirmation_button_not_found_or_click_failed",
                error=str(e),
                url=redact_url(page.url),
            )
            await self._log_page_summary(page)
            await self._save_debug_diagnostics(page, "button_not_found")
            return False

    async def _log_page_summary(
        self,
        page: Page,
        event: str = "confirmation_page_summary",
        expected_selector: Optional[str] = None,
    ) -> None:
        """Log a compact summary of the current page for diagnosing selector changes.

        Lists visible headings, buttons (text + data-uia), input fields (names and
        types only, never values) and data-uia markers, plus a short text excerpt.

        Args:
            page: Playwright page
            event: Log event name
            expected_selector: Selector that was looked for (defaults to the
                confirmation button)
        """
        try:
            summary = await page.evaluate(_PAGE_SUMMARY_JS)
            logger.error(
                event,
                url=redact_url(page.url),
                expected_selector=expected_selector or (
                    f'button[{self.settings.button_search_attr_name}='
                    f'"{self.settings.button_search_attr_value}"]'
                ),
                **summary,
            )
        except Exception as e:
            logger.warning("failed_to_summarize_page", error=str(e))


class BrowserPool:
    """Manages a pool of browser instances for concurrent processing."""

    def __init__(self, settings: Settings, pool_size: int = 1):
        """Initialize browser pool.

        Args:
            settings: Application settings
            pool_size: Number of browser instances to maintain
        """
        self.settings = settings
        self.pool_size = pool_size
        self.browsers: list[NetflixBrowserAutomation] = []
        self._semaphore = asyncio.Semaphore(pool_size)

    async def initialize(self) -> None:
        """Initialize browser pool."""
        logger.info("initializing_browser_pool", size=self.pool_size)

        for i in range(self.pool_size):
            browser = NetflixBrowserAutomation(self.settings)
            await browser.initialize()
            self.browsers.append(browser)

        logger.info("browser_pool_initialized")

    async def cleanup(self) -> None:
        """Clean up all browsers in pool."""
        logger.info("cleaning_up_browser_pool")

        for browser in self.browsers:
            await browser.cleanup()

        self.browsers.clear()

    async def process_link(self, url: str) -> bool:
        """Process verification link using available browser from pool.

        Args:
            url: Verification URL

        Returns:
            True if successful
        """
        import time

        async with self._semaphore:
            # Use first available browser (simple round-robin)
            browser = self.browsers[0] if self.browsers else None

            if not browser:
                logger.error("no_browser_available")
                return False

            result = await browser.process_verification_link(url)
            return result

    async def get_travel_code(self, url: str) -> TravelCodeResult:
        """Read a temporary access code using an available browser from the pool.

        Args:
            url: "Get Code" URL from the access code email

        Returns:
            TravelCodeResult with the code or the failure reason
        """
        async with self._semaphore:
            browser = self.browsers[0] if self.browsers else None

            if not browser:
                logger.error("no_browser_available")
                return TravelCodeResult(error="browser_error")

            return await browser.get_travel_code(url)
