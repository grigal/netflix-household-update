"""Tests for the email -> link -> browser queue pipeline in NetflixHouseholdUpdater."""

import asyncio

import pytest

from src.config import Settings
from src.main import NetflixHouseholdUpdater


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
    def __init__(self, fail_on=()):
        self.fail_on = set(fail_on)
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
    monitor = FakeMonitor(["m1", "m2", "m3"], {"m1": "https://a", "m3": "https://c"})
    pool = FakeBrowserPool()
    app = NetflixHouseholdUpdater(settings, email_monitor=monitor, browser_pool=pool)

    await _run_until(app, lambda: len(pool.processed) == 2)

    assert pool.processed == ["https://a", "https://c"]


async def test_browser_failure_does_not_stop_later_links(settings):
    monitor = FakeMonitor(["m1", "m2"], {"m1": "https://bad", "m2": "https://good"})
    pool = FakeBrowserPool(fail_on={"https://bad"})
    app = NetflixHouseholdUpdater(settings, email_monitor=monitor, browser_pool=pool)

    await _run_until(app, lambda: len(pool.processed) == 2)

    assert pool.processed == ["https://bad", "https://good"]
