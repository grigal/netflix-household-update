"""Unit tests for browser automation, using the in-memory FakePage.

Each private step (_open_link, _read_travel_code, ...) is tested on its own;
the public methods are tested with those steps replaced, so a change to one
step only touches its own tests.
"""

from unittest.mock import AsyncMock, patch

import pytest
from structlog.testing import capture_logs
from tenacity import wait_none

from src.browser import BrowserPool, NetflixBrowserAutomation, TravelCodeResult
from tests.builders import HOUSEHOLD_LINK, TRAVEL_LINK
from tests.fake_page import Element, FakeContext, FakePage, Screen

LOGIN_URL = "https://www.netflix.com/login"
BROWSE_URL = "https://www.netflix.com/browse"
CURRENT_BUTTON = 'button[data-uia="update-household-confirm-cta"]'
OLD_BUTTON = 'button[data-uia="set-primary-location-action"]'
CODE = '[data-uia="travel-verification-otp"]'
PANEL = '[data-uia="travel-verification"]'
EMAIL_FIELD = 'input[name="userLoginId"]'
PASSWORD_FIELD = 'input[name="password"]'
SIGN_IN = 'button[data-uia="sign-in-button"]'

LOGIN_SCREEN = Screen({EMAIL_FIELD: Element(), PASSWORD_FIELD: Element(), SIGN_IN: Element()})
EXPIRED_SCREEN = Screen(body="Sorry, this link has expired.")


@pytest.fixture
def browser(settings):
    return NetflixBrowserAutomation(settings)


def _events(logs):
    return [entry["event"] for entry in logs]


class TestIsLinkExpired:
    @pytest.mark.parametrize(
        "text",
        [
            "This link has expired",
            "This LINK IS NO LONGER VALID.",
            "That link has already been used",
            "Your request has expired",
            "We are unable to process your request",
        ],
    )
    async def test_expired_phrases(self, browser, text):
        assert await browser._is_link_expired(FakePage(url="u", routes={"u": Screen(body=text)}))

    async def test_normal_page(self, browser):
        page = FakePage(url="u", routes={"u": Screen(body="Confirm Update")})
        assert not await browser._is_link_expired(page)

    async def test_error_reading_page_counts_as_not_expired(self, browser):
        page = FakePage()
        page.locator = lambda selector: (_ for _ in ()).throw(RuntimeError("detached"))
        assert not await browser._is_link_expired(page)


class TestIsLoginPage:
    async def test_login_form(self, browser):
        assert await browser._is_login_page(FakePage(url=LOGIN_URL, routes={LOGIN_URL: LOGIN_SCREEN}))

    async def test_other_page(self, browser):
        assert not await browser._is_login_page(FakePage())

    async def test_error_counts_as_not_login(self, browser):
        page = FakePage()
        page.locator = lambda selector: (_ for _ in ()).throw(RuntimeError("detached"))
        assert not await browser._is_login_page(page)


class TestLogin:
    def _page(self, *buttons):
        elements = {EMAIL_FIELD: Element(), PASSWORD_FIELD: Element()}
        elements.update({b: Element() for b in buttons})
        return FakePage(url=LOGIN_URL, routes={LOGIN_URL: Screen(elements)})

    @pytest.fixture(autouse=True)
    def _no_diagnostics(self, browser):
        browser._save_debug_diagnostics = AsyncMock()

    async def test_fills_credentials_and_clicks_sign_in(self, browser):
        page = self._page(SIGN_IN)

        assert await browser._login_to_netflix(page)
        assert page.screen.elements[EMAIL_FIELD].value == "user@example.com"
        assert page.screen.elements[PASSWORD_FIELD].value == "pw"
        assert page.screen.elements[SIGN_IN].clicks == 1

    @pytest.mark.parametrize(
        "button",
        ['button[data-uia="login-submit-button"]', 'button[type="submit"]', ".login-button"],
    )
    async def test_falls_back_to_other_sign_in_buttons(self, browser, button):
        page = self._page(button)
        assert await browser._login_to_netflix(page)
        assert page.screen.elements[button].clicks == 1

    async def test_missing_form_fails(self, browser):
        assert not await browser._login_to_netflix(FakePage())
        browser._save_debug_diagnostics.assert_awaited_once()

    async def test_missing_button_fails(self, browser):
        assert not await browser._login_to_netflix(self._page())
        browser._save_debug_diagnostics.assert_awaited_once()

    async def test_slow_load_after_leaving_login_page_succeeds(self, browser):
        page = self._page(SIGN_IN)
        page.screen.elements[SIGN_IN].on_click = lambda p: p.show(BROWSE_URL)
        page.load_state_error = TimeoutError()
        assert await browser._login_to_netflix(page)

    async def test_still_on_login_page_after_timeout_fails(self, browser):
        page = self._page(SIGN_IN)
        page.load_state_error = TimeoutError()
        assert not await browser._login_to_netflix(page)


class TestOpenLink:
    """_open_link with real page navigation and login replaced by a stub."""

    def _page(self, link, link_screen=None):
        return FakePage(routes={link: link_screen or Screen(body="ok"), LOGIN_URL: LOGIN_SCREEN})

    def _login_lands_on(self, browser, url, ok=True):
        async def login(page):
            page.show(url)
            return ok

        browser._login_to_netflix = AsyncMock(side_effect=login)

    async def test_already_signed_in(self, browser):
        page = self._page(TRAVEL_LINK)
        assert await browser._open_link(page, TRAVEL_LINK) is None
        assert page.visited == [TRAVEL_LINK]

    async def test_expired_link(self, browser):
        page = self._page(TRAVEL_LINK, EXPIRED_SCREEN)
        assert await browser._open_link(page, TRAVEL_LINK) == "link_expired"

    async def test_login_then_back_on_link(self, browser):
        page = self._page(TRAVEL_LINK, LOGIN_SCREEN)  # first visit asks to sign in

        async def login(p):
            p.routes[TRAVEL_LINK] = Screen(body="code page")
            p.show(TRAVEL_LINK)
            return True

        browser._login_to_netflix = AsyncMock(side_effect=login)

        assert await browser._open_link(page, TRAVEL_LINK) is None
        browser._login_to_netflix.assert_awaited_once()
        assert page.visited == [TRAVEL_LINK]

    async def test_login_landing_elsewhere_reopens_link(self, browser):
        page = self._page(TRAVEL_LINK)
        page.routes[TRAVEL_LINK] = LOGIN_SCREEN
        page.routes[BROWSE_URL] = Screen(body="Home")

        async def login(p):
            p.routes[TRAVEL_LINK] = Screen(body="code page")
            p.show(BROWSE_URL)
            return True

        browser._login_to_netflix = AsyncMock(side_effect=login)

        assert await browser._open_link(page, TRAVEL_LINK) is None
        assert page.visited == [TRAVEL_LINK, TRAVEL_LINK]
        assert page.screen.body == "code page"

    async def test_login_failure(self, browser):
        page = self._page(TRAVEL_LINK, LOGIN_SCREEN)
        self._login_lands_on(browser, LOGIN_URL, ok=False)
        assert await browser._open_link(page, TRAVEL_LINK) == "login_failed"

    async def test_link_expired_after_login(self, browser):
        page = self._page(TRAVEL_LINK, LOGIN_SCREEN)

        async def login(p):
            p.routes[TRAVEL_LINK] = EXPIRED_SCREEN
            p.show(TRAVEL_LINK)
            return True

        browser._login_to_netflix = AsyncMock(side_effect=login)
        assert await browser._open_link(page, TRAVEL_LINK) == "link_expired"

    async def test_redirect_wait_timeout_is_tolerated(self, browser):
        page = self._page(TRAVEL_LINK, LOGIN_SCREEN)
        page.wait_for_url_error = TimeoutError()

        async def login(p):
            p.routes[TRAVEL_LINK] = Screen(body="ok")
            p.show(TRAVEL_LINK)
            return True

        browser._login_to_netflix = AsyncMock(side_effect=login)
        assert await browser._open_link(page, TRAVEL_LINK) is None

    async def test_logs_no_token(self, browser):
        with capture_logs() as logs:
            await browser._open_link(self._page(TRAVEL_LINK), TRAVEL_LINK)
        assert "SECRET" not in str(logs)


class TestReadTravelCode:
    def _page(self, elements):
        return FakePage(url="u", routes={"u": Screen(elements)})

    async def test_code_element(self, browser):
        assert await browser._read_travel_code(self._page({CODE: Element(" 3774\n")})) == "3774"

    @pytest.mark.parametrize("code", ["1234", "12345678"])
    async def test_code_lengths(self, browser, code):
        assert await browser._read_travel_code(self._page({CODE: Element(code)})) == code

    async def test_falls_back_to_panel_when_element_renamed(self, browser):
        page = self._page({PANEL: Element("Use this code\n3774\nexpires after 15 minutes")})
        with capture_logs() as logs:
            assert await browser._read_travel_code(page) == "3774"
        assert "travel_code_found_by_fallback" in _events(logs)

    async def test_unexpected_element_text_falls_back(self, browser):
        page = self._page({CODE: Element("Loading…"), PANEL: Element("Code: 3774")})
        assert await browser._read_travel_code(page) == "3774"

    @pytest.mark.parametrize(
        "elements",
        [{}, {PANEL: Element("No code here, expires in 15 minutes")}, {CODE: Element("123")}],
    )
    async def test_no_code(self, browser, elements):
        assert await browser._read_travel_code(self._page(elements)) is None

    async def test_code_is_never_logged(self, browser):
        with capture_logs() as logs:
            await browser._read_travel_code(self._page({PANEL: Element("3774")}))
        assert "3774" not in str(logs)


class TestClickConfirmationButton:
    @pytest.fixture(autouse=True)
    def _no_diagnostics(self, browser):
        browser._save_debug_diagnostics = AsyncMock()
        browser._log_page_summary = AsyncMock()

    @pytest.mark.parametrize("selector", [CURRENT_BUTTON, OLD_BUTTON])
    async def test_clicks_current_or_old_button(self, browser, selector):
        value = selector.split('"')[1]
        button = Element("Confirm Update", attrs={"data-uia": value})
        page = FakePage(url="u", routes={"u": Screen({selector: button})})

        with capture_logs() as logs:
            assert await browser._click_confirmation_button(page)

        assert button.clicks == 1
        assert {"event": "confirmation_button_clicked", "data_uia": value} in [
            {k: e[k] for k in ("event", "data_uia") if k in e} for e in logs
        ]

    async def test_configured_button_name(self, settings):
        settings.button_search_attr_value = "brand-new-cta"
        browser = NetflixBrowserAutomation(settings)
        button = Element()
        page = FakePage(url="u", routes={"u": Screen({'button[data-uia="brand-new-cta"]': button})})
        assert await browser._click_confirmation_button(page)
        assert button.clicks == 1

    async def test_missing_button_logs_summary_and_saves_page(self, browser):
        assert not await browser._click_confirmation_button(FakePage())
        browser._log_page_summary.assert_awaited_once()
        browser._save_debug_diagnostics.assert_awaited_once()


class TestDiagnostics:
    async def test_page_summary_is_logged_with_expected_selector(self, browser):
        page = FakePage(url=HOUSEHOLD_LINK)
        page.summary = {**page.summary, "title": "Netflix"}

        with capture_logs() as logs:
            await browser._log_page_summary(page, event="travel_code_page_summary", expected_selector=CODE)

        assert logs[0]["event"] == "travel_code_page_summary"
        assert logs[0]["expected_selector"] == CODE
        assert logs[0]["title"] == "Netflix"
        assert "SECRET" not in str(logs)

    async def test_summary_defaults_to_confirmation_button(self, browser):
        with capture_logs() as logs:
            await browser._log_page_summary(FakePage())
        assert logs[0]["event"] == "confirmation_page_summary"
        assert logs[0]["expected_selector"] == browser.settings.confirmation_button_selector

    async def test_summary_failure_is_swallowed(self, browser):
        page = FakePage()
        page.evaluate = AsyncMock(side_effect=RuntimeError("closed"))
        await browser._log_page_summary(page)

    async def test_saves_screenshot_and_html(self, browser, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        await browser._save_debug_diagnostics(FakePage(), "button_not_found")
        assert (tmp_path / "metrics" / "debug_button_not_found.png").exists()
        assert (tmp_path / "metrics" / "debug_button_not_found.html").exists()

    async def test_save_failure_is_swallowed(self, browser, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        page = FakePage()
        page.screenshot = AsyncMock(side_effect=RuntimeError("closed"))
        await browser._save_debug_diagnostics(page, "x")


class TestGetTravelCode:
    """get_travel_code with _open_link and _read_travel_code stubbed."""

    @pytest.fixture
    def page(self, browser):
        page = FakePage()
        browser.context = FakeContext(page)
        browser._open_link = AsyncMock(return_value=None)
        browser._read_travel_code = AsyncMock(return_value="3774")
        browser._log_page_summary = AsyncMock()
        browser._save_debug_diagnostics = AsyncMock()
        return page

    async def test_requires_initialized_browser(self, browser):
        with pytest.raises(RuntimeError):
            await browser.get_travel_code(TRAVEL_LINK)

    async def test_code(self, browser, page):
        assert await browser.get_travel_code(TRAVEL_LINK) == TravelCodeResult(code="3774")
        browser._open_link.assert_awaited_once_with(page, TRAVEL_LINK)
        assert page.closed

    @pytest.mark.parametrize("reason", ["link_expired", "login_failed"])
    async def test_open_failure_is_passed_on(self, browser, page, reason):
        browser._open_link.return_value = reason
        assert await browser.get_travel_code(TRAVEL_LINK) == TravelCodeResult(error=reason)
        browser._read_travel_code.assert_not_awaited()
        assert page.closed

    async def test_code_not_found(self, browser, page):
        browser._read_travel_code.return_value = None
        assert await browser.get_travel_code(TRAVEL_LINK) == TravelCodeResult(error="code_not_found")
        assert browser._log_page_summary.await_args.kwargs["event"] == "travel_code_page_summary"
        browser._save_debug_diagnostics.assert_awaited_once()

    async def test_browser_error(self, browser, page):
        browser._open_link.side_effect = RuntimeError("crashed")
        assert await browser.get_travel_code(TRAVEL_LINK) == TravelCodeResult(error="browser_error")
        assert page.closed

    async def test_logs_neither_code_nor_token(self, browser, page):
        with capture_logs() as logs:
            await browser.get_travel_code(TRAVEL_LINK)
        assert "3774" not in str(logs)
        assert "SECRET" not in str(logs)


class TestProcessVerificationLink:
    """process_verification_link with _open_link and the button click stubbed."""

    @pytest.fixture(autouse=True)
    def _no_retry_wait(self, monkeypatch):
        monkeypatch.setattr(
            NetflixBrowserAutomation.process_verification_link.retry, "wait", wait_none()
        )

    @pytest.fixture
    def page(self, browser):
        page = FakePage()
        browser.context = FakeContext(page)
        browser._open_link = AsyncMock(return_value=None)
        browser._click_confirmation_button = AsyncMock(return_value=True)
        return page

    async def test_requires_initialized_browser(self, browser):
        with pytest.raises(RuntimeError):
            await browser.process_verification_link(HOUSEHOLD_LINK)

    @pytest.mark.parametrize("clicked", [True, False])
    async def test_returns_click_result(self, browser, page, clicked):
        browser._click_confirmation_button.return_value = clicked
        assert await browser.process_verification_link(HOUSEHOLD_LINK) is clicked
        assert page.closed

    async def test_unusable_link_is_not_clicked(self, browser, page):
        browser._open_link.return_value = "link_expired"
        assert await browser.process_verification_link(HOUSEHOLD_LINK) is False
        browser._click_confirmation_button.assert_not_awaited()

    async def test_browser_error(self, browser, page):
        browser._open_link.side_effect = RuntimeError("crashed")
        assert await browser.process_verification_link(HOUSEHOLD_LINK) is False
        assert page.closed


class TestLifecycle:
    async def test_initialize_launches_headless_chromium(self, browser):
        playwright = AsyncMock()
        starter = AsyncMock()
        starter.start.return_value = playwright
        with patch("src.browser.async_playwright", return_value=starter):
            await browser.initialize()

        launch = playwright.chromium.launch
        assert launch.await_args.kwargs["headless"] is True
        assert browser.context is launch.return_value.new_context.return_value

    async def test_initialize_failure_is_raised(self, browser):
        starter = AsyncMock()
        starter.start.side_effect = RuntimeError("no chromium")
        with patch("src.browser.async_playwright", return_value=starter), pytest.raises(RuntimeError):
            await browser.initialize()

    async def test_cleanup_closes_everything(self, browser):
        browser.context, browser.browser, browser.playwright = AsyncMock(), AsyncMock(), AsyncMock()
        await browser.cleanup()
        browser.context.close.assert_awaited_once()
        browser.browser.close.assert_awaited_once()
        browser.playwright.stop.assert_awaited_once()

    async def test_cleanup_of_partial_or_broken_browser_does_not_raise(self, browser):
        browser.browser = AsyncMock()
        browser.browser.close.side_effect = RuntimeError("already closed")
        await browser.cleanup()


class TestBrowserPool:
    @pytest.fixture
    def pool(self, settings):
        return BrowserPool(settings)

    async def test_without_browser(self, pool):
        assert await pool.process_link(HOUSEHOLD_LINK) is False
        assert await pool.get_travel_code(TRAVEL_LINK) == TravelCodeResult(error="browser_error")

    async def test_delegates_to_browser(self, pool):
        browser = AsyncMock()
        browser.process_verification_link.return_value = True
        browser.get_travel_code.return_value = TravelCodeResult(code="3774")
        pool.browsers = [browser]

        assert await pool.process_link(HOUSEHOLD_LINK) is True
        assert await pool.get_travel_code(TRAVEL_LINK) == TravelCodeResult(code="3774")
        browser.process_verification_link.assert_awaited_once_with(HOUSEHOLD_LINK)
        browser.get_travel_code.assert_awaited_once_with(TRAVEL_LINK)

    async def test_initialize_and_cleanup(self, settings):
        pool = BrowserPool(settings, pool_size=2)
        with patch.object(NetflixBrowserAutomation, "initialize", AsyncMock()), patch.object(
            NetflixBrowserAutomation, "cleanup", AsyncMock()
        ) as cleanup:
            await pool.initialize()
            assert len(pool.browsers) == 2
            await pool.cleanup()

        assert cleanup.await_count == 2
        assert pool.browsers == []
