"""Tests for the email -> link -> browser queue pipeline in NetflixHouseholdUpdater."""

import asyncio
from unittest.mock import AsyncMock

import pytest
from structlog.testing import capture_logs

from src.browser import TravelCodeResult
from src.main import NetflixHouseholdUpdater
from src.parsers import NetflixRequest, Requester, RequestKind


def household(link):
    return NetflixRequest(RequestKind.HOUSEHOLD, link)


def travel(link):
    return NetflixRequest(RequestKind.TRAVEL_CODE, link, Requester("Monika", "iPhone"))


class FakeMonitor:
    """Yields fixed message IDs, then idles like a real polling loop."""

    def __init__(self, message_ids=(), links=None):
        self.message_ids = message_ids
        self.links = links or {}
        self.calls = []

    async def connect(self):
        self.calls.append("monitor.connect")

    async def disconnect(self):
        self.calls.append("monitor.disconnect")

    def stop(self):
        self.calls.append("monitor.stop")

    async def monitor_with_polling(self, poll_interval=3):
        for message_id in self.message_ids:
            yield message_id
        await asyncio.Event().wait()

    async def process_email_by_id(self, email_id):
        return self.links.get(email_id)


class FakeBrowserPool:
    def __init__(self, fail_on=(), codes=None):
        self.fail_on = set(fail_on)
        self.codes = codes or {}
        self.processed = []
        self.calls = []

    async def initialize(self):
        self.calls.append("browser.initialize")

    async def cleanup(self):
        self.calls.append("browser.cleanup")

    async def process_link(self, link):
        self.processed.append(link)
        if link in self.fail_on:
            raise RuntimeError("browser crashed")
        return True

    async def get_travel_code(self, link):
        self.processed.append(link)
        if link in self.fail_on:
            raise RuntimeError("browser crashed")
        code = self.codes.get(link)
        return TravelCodeResult(code=code) if code else TravelCodeResult(error="code_not_found")


class FakeNotifier:
    def __init__(self, ok=True):
        self.ok = ok
        self.sent = []

    async def send(self, text):
        self.sent.append(text)
        return self.ok


async def _run_until(app, condition, timeout=5.0):
    task = asyncio.create_task(app.run_workers())
    try:
        async with asyncio.timeout(timeout):
            while not condition():
                await asyncio.sleep(0.01)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_links_reach_browser_and_emails_without_links_are_skipped(settings):
    monitor = FakeMonitor(["m1", "m2", "m3"], {"m1": household("https://a"), "m3": household("https://c")})
    pool = FakeBrowserPool()
    notifier = FakeNotifier()
    app = NetflixHouseholdUpdater(settings, email_monitor=monitor, browser_pool=pool, notifier=notifier)

    await _run_until(app, lambda: len(pool.processed) == 2)

    assert pool.processed == ["https://a", "https://c"]
    assert notifier.sent == []  # household results are not posted to Slack


async def test_browser_failure_does_not_stop_later_links(settings):
    monitor = FakeMonitor(["m1", "m2"], {"m1": household("https://bad"), "m2": household("https://good")})
    pool = FakeBrowserPool(fail_on={"https://bad"})
    app = NetflixHouseholdUpdater(
        settings, email_monitor=monitor, browser_pool=pool, notifier=FakeNotifier()
    )

    await _run_until(app, lambda: len(pool.processed) == 2)

    assert pool.processed == ["https://bad", "https://good"]


async def test_travel_codes_and_failures_go_to_slack(settings):
    monitor = FakeMonitor(
        ["m1", "m2", "m3"],
        {"m1": travel("https://code"), "m2": household("https://house"), "m3": travel("https://nocode")},
    )
    pool = FakeBrowserPool(codes={"https://code": "3774"})
    notifier = FakeNotifier()
    app = NetflixHouseholdUpdater(settings, email_monitor=monitor, browser_pool=pool, notifier=notifier)

    await _run_until(app, lambda: len(notifier.sent) == 2)

    assert pool.processed == ["https://code", "https://house", "https://nocode"]
    assert notifier.sent[0].startswith(":key: Netflix code: *3774*\nMonika · iPhone")
    assert notifier.sent[1].startswith(":warning: Netflix code request from Monika · iPhone")


async def test_travel_code_browser_crash_does_not_stop_later_links(settings):
    monitor = FakeMonitor(["m1", "m2"], {"m1": travel("https://bad"), "m2": household("https://good")})
    pool = FakeBrowserPool(fail_on={"https://bad"})
    notifier = FakeNotifier()
    app = NetflixHouseholdUpdater(settings, email_monitor=monitor, browser_pool=pool, notifier=notifier)

    await _run_until(app, lambda: len(pool.processed) == 2)

    assert pool.processed == ["https://bad", "https://good"]


class TestSendTravelCode:
    """_send_travel_code on its own, without the queues."""

    def _app(self, settings, codes=None, slack_ok=True):
        notifier = FakeNotifier(ok=slack_ok)
        app = NetflixHouseholdUpdater(
            settings,
            email_monitor=FakeMonitor(),
            browser_pool=FakeBrowserPool(codes=codes),
            notifier=notifier,
        )
        return app, notifier

    async def test_code_delivered(self, settings):
        app, notifier = self._app(settings, codes={"https://code": "3774"})
        assert await app._send_travel_code(travel("https://code")) is True
        assert "*3774*" in notifier.sent[0]

    async def test_slack_failure_is_reported(self, settings):
        app, _ = self._app(settings, codes={"https://code": "3774"}, slack_ok=False)
        assert await app._send_travel_code(travel("https://code")) is False

    async def test_missing_code_posts_warning(self, settings):
        app, notifier = self._app(settings)
        assert await app._send_travel_code(travel("https://nocode")) is False
        assert notifier.sent[0].startswith(":warning:")
        assert "code wasn't on the page" in notifier.sent[0]

    async def test_unknown_requester(self, settings):
        app, notifier = self._app(settings, codes={"https://code": "3774"})
        await app._send_travel_code(NetflixRequest(RequestKind.TRAVEL_CODE, "https://code"))
        assert "unknown profile" in notifier.sent[0]

    async def test_code_is_not_logged(self, settings):
        app, _ = self._app(settings, codes={"https://code": "3774"})
        with capture_logs() as logs:
            await app._send_travel_code(travel("https://code"))
        assert "3774" not in str(logs)


class TestLifecycle:
    def _app(self, settings):
        monitor, pool = FakeMonitor(), FakeBrowserPool()
        app = NetflixHouseholdUpdater(
            settings, email_monitor=monitor, browser_pool=pool, notifier=FakeNotifier()
        )
        return app, monitor, pool

    async def test_initialize_starts_browser_before_gmail(self, settings):
        app, monitor, pool = self._app(settings)
        await app.initialize()
        assert pool.calls + monitor.calls == ["browser.initialize", "monitor.connect"]

    async def test_cleanup_stops_gmail_and_browser(self, settings):
        app, monitor, pool = self._app(settings)
        await app.cleanup()
        assert monitor.calls == ["monitor.stop", "monitor.disconnect"]
        assert pool.calls == ["browser.cleanup"]

    async def test_run_cleans_up_after_workers_stop(self, settings):
        app, monitor, pool = self._app(settings)
        app.run_workers = AsyncMock(side_effect=RuntimeError("worker died"))

        with pytest.raises(RuntimeError):
            await app.run()

        assert "browser.cleanup" in pool.calls
        assert "monitor.disconnect" in monitor.calls

    async def test_shutdown_cancels_worker_tasks(self, settings):
        app, _, _ = self._app(settings)
        task = asyncio.create_task(asyncio.Event().wait())
        app._worker_tasks.add(task)

        app.shutdown()

        await asyncio.gather(task, return_exceptions=True)
        assert task.cancelled()
        assert app._shutdown_event.is_set()

    def test_default_components(self, settings):
        app = NetflixHouseholdUpdater(settings)
        assert type(app.email_monitor).__name__ == "GmailMonitor"
        assert type(app.browser_pool).__name__ == "BrowserPool"
        assert type(app.notifier).__name__ == "SlackNotifier"
