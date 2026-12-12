"""Tests for the email -> link -> browser queue pipeline in NetflixHouseholdUpdater."""

import asyncio

import pytest

from src.browser import TravelCodeResult
from src.config import Settings
from src.main import NetflixHouseholdUpdater
from src.parsers import NetflixRequest, Requester, RequestKind


def household(link):
    return NetflixRequest(RequestKind.HOUSEHOLD, link)


def travel(link):
    return NetflixRequest(RequestKind.TRAVEL_CODE, link, Requester("Monika", "iPhone"))


class FakeMonitor:
    """Yields fixed message IDs, then idles like a real polling loop."""

    def __init__(self, message_ids, links):
        self.message_ids = message_ids
        self.links = links

    async def connect(self):
        pass

    async def disconnect(self):
        pass

    def stop(self):
        pass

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

    async def initialize(self):
        pass

    async def cleanup(self):
        pass

    async def process_link(self, link):
        self.processed.append(link)
        if link in self.fail_on:
            raise RuntimeError("browser crashed")
        return True

    async def get_travel_code(self, link):
        self.processed.append(link)
        code = self.codes.get(link)
        return TravelCodeResult(code=code) if code else TravelCodeResult(error="code_not_found")


class FakeNotifier:
    def __init__(self):
        self.sent = []

    async def send(self, text):
        self.sent.append(text)
        return True


@pytest.fixture
def settings():
    return Settings(netflix_user="user@example.com", netflix_pass="pw", _env_file=None)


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
