"""Unit tests for the Gmail API monitor.

The Gmail service is replaced by a MagicMock, so no network or OAuth is needed.
"""

import base64
import ssl
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from googleapiclient.errors import HttpError
from structlog.testing import capture_logs

from src.gmail_monitor import CircuitBreaker, GmailMonitor
from src.parsers import RequestKind
from tests.builders import (
    HOUSEHOLD_LINK,
    TRAVEL_LINK,
    TRAVEL_SUBJECT,
    make_email,
    make_settings,
)

READ = {"removeLabelIds": ["UNREAD"]}
MOVED = {"addLabelIds": ["Label_1"], "removeLabelIds": ["UNREAD", "INBOX"]}


@pytest.fixture
def service():
    return MagicMock()


@pytest.fixture
def monitor(settings, service):
    m = GmailMonitor(settings)
    m.service = service
    m._move_to_label_id = "Label_1"
    return m


def _http_error(status):
    return HttpError(MagicMock(status=status, reason="err"), b"{}")


def _list_returns(service, *responses):
    service.users().messages().list().execute.side_effect = list(responses)


def _serve(service, raw):
    service.users().messages().get().execute.return_value = {
        "raw": base64.urlsafe_b64encode(raw).decode()
    }


def _modify_bodies(service):
    return [c.kwargs["body"] for c in service.users().messages().modify.call_args_list]


class TestSearchQuery:
    def test_single_sender_unread_excluding_label(self, monitor):
        assert monitor._build_search_query() == (
            "from:info@account.netflix.com is:unread -label:Netflix"
        )

    def test_multiple_senders_without_label(self):
        settings = make_settings(
            sender_emails=["a@netflix.com", "b@netflix.com"], move_emails_to_mailbox=False
        )
        assert GmailMonitor(settings)._build_search_query() == (
            "(from:a@netflix.com OR from:b@netflix.com) is:unread"
        )


class TestCheckForNewMessages:
    async def test_requires_connection(self, settings):
        with pytest.raises(RuntimeError):
            await GmailMonitor(settings).check_for_new_messages()

    async def test_empty_inbox(self, monitor, service):
        _list_returns(service, {})
        assert await monitor.check_for_new_messages() is None

    async def test_first_check_sets_baseline_then_returns_newer_messages(self, monitor, service):
        _list_returns(
            service,
            {"messages": [{"id": "m1"}]},
            {"messages": [{"id": "m3"}, {"id": "m2"}, {"id": "m1"}]},
            {"messages": [{"id": "m3"}, {"id": "m2"}, {"id": "m1"}]},
        )
        assert await monitor.check_for_new_messages() == ["m1"]
        assert await monitor.check_for_new_messages() == ["m3", "m2"]
        assert await monitor.check_for_new_messages() is None

    async def test_http_error_returns_none(self, monitor, service):
        service.users().messages().list().execute.side_effect = _http_error(400)
        assert await monitor.check_for_new_messages() is None

    async def test_unexpected_error_returns_none(self, monitor, service):
        service.users().messages().list().execute.side_effect = ValueError("bad")
        assert await monitor.check_for_new_messages() is None

    async def test_ssl_error_is_raised_for_the_circuit_breaker(self, monitor, service):
        service.users().messages().list().execute.side_effect = ssl.SSLError("handshake")
        with pytest.raises(ssl.SSLError):
            await monitor.check_for_new_messages()

    async def test_connection_error_reconnects_and_retries(self, monitor, service):
        service.users().messages().list().execute.side_effect = ConnectionResetError()
        fresh = MagicMock()
        fresh.users().messages().list().execute.return_value = {"messages": [{"id": "m1"}]}
        monitor.authenticator.get_credentials = MagicMock()

        with patch("src.gmail_monitor.build", return_value=fresh):
            assert await monitor.check_for_new_messages() == ["m1"]
        assert monitor.service is fresh

    async def test_failed_reconnect_returns_none(self, monitor, service):
        service.users().messages().list().execute.side_effect = ConnectionResetError()
        monitor.authenticator.get_credentials = MagicMock(side_effect=OSError("offline"))
        assert await monitor.check_for_new_messages() is None


class TestFetchEmail:
    async def test_decodes_raw_email(self, monitor, service):
        _serve(service, b"From: x\r\n\r\nbody")
        assert await monitor.fetch_email_by_id("m1") == ("m1", b"From: x\r\n\r\nbody")

    @pytest.mark.parametrize("error", [_http_error(404), KeyError("raw")])
    async def test_errors_return_none(self, monitor, service, error):
        service.users().messages().get().execute.side_effect = error
        assert await monitor.fetch_email_by_id("m1") is None

    async def test_requires_connection(self, settings):
        with pytest.raises(RuntimeError):
            await GmailMonitor(settings).fetch_email_by_id("m1")


class TestMarkProcessed:
    async def test_moves_out_of_inbox_to_label(self, monitor, service):
        await monitor.mark_email_as_processed("m1")
        assert _modify_bodies(service) == [MOVED]

    async def test_only_marks_read_and_stays_in_inbox_when_moving_is_off(self, monitor, service):
        monitor.settings.move_emails_to_mailbox = False
        await monitor.mark_email_as_processed("m1")
        assert _modify_bodies(service) == [READ]

    async def test_only_marks_read_and_stays_in_inbox_without_label(self, monitor, service):
        monitor._move_to_label_id = None
        await monitor.mark_email_as_processed("m1")
        assert _modify_bodies(service) == [READ]

    @pytest.mark.parametrize("error", [_http_error(500), ValueError("bad")])
    async def test_errors_are_logged_not_raised(self, monitor, service, error):
        service.users().messages().modify().execute.side_effect = error
        await monitor.mark_email_as_processed("m1")

    async def test_requires_connection(self, settings):
        with pytest.raises(RuntimeError):
            await GmailMonitor(settings).mark_email_as_processed("m1")


class TestLabel:
    async def test_existing_label(self, monitor, service):
        service.users().labels().list().execute.return_value = {
            "labels": [{"name": "INBOX", "id": "INBOX"}, {"name": "Netflix", "id": "Label_7"}]
        }
        assert await monitor._get_or_create_label("Netflix") == "Label_7"
        service.users().labels().create.assert_not_called()

    async def test_creates_missing_label(self, monitor, service):
        service.users().labels().list().execute.return_value = {"labels": []}
        service.users().labels().create().execute.return_value = {"id": "Label_8"}
        assert await monitor._get_or_create_label("Netflix") == "Label_8"

    @pytest.mark.parametrize("error", [_http_error(403), ValueError("bad")])
    async def test_errors_return_none(self, monitor, service, error):
        service.users().labels().list().execute.side_effect = error
        assert await monitor._get_or_create_label("Netflix") is None

    async def test_without_service(self, settings):
        assert await GmailMonitor(settings)._get_or_create_label("Netflix") is None


class TestConnect:
    @pytest.fixture
    def built(self, settings):
        monitor = GmailMonitor(settings)
        monitor.authenticator.get_credentials = MagicMock()
        service = MagicMock()
        with patch("src.gmail_monitor.build", return_value=service):
            yield monitor, service

    async def test_builds_service_and_caches_label(self, built):
        monitor, service = built
        service.users().labels().list().execute.return_value = {
            "labels": [{"name": "Netflix", "id": "Label_7"}]
        }
        await monitor.connect()
        assert monitor.service is service
        assert monitor._move_to_label_id == "Label_7"

    async def test_label_failure_still_connects(self, built):
        monitor, service = built
        service.users().labels().list().execute.side_effect = _http_error(403)
        with capture_logs() as logs:
            await monitor.connect()
        assert monitor.service is service
        assert "label_lookup_failed" in [e["event"] for e in logs]

    async def test_skips_label_when_moving_is_off(self, built):
        monitor, service = built
        monitor.settings.move_emails_to_mailbox = False
        await monitor.connect()
        service.users().labels().list.assert_not_called()

    async def test_disconnect(self, built):
        monitor, _ = built
        await monitor.connect()
        await monitor.disconnect()
        assert monitor.service is None


class TestProcessEmail:
    async def test_household_email(self, monitor, service):
        _serve(service, make_email())

        request = await monitor.process_email_by_id("m1")

        assert request.kind is RequestKind.HOUSEHOLD
        assert request.link == HOUSEHOLD_LINK
        assert _modify_bodies(service) == [MOVED]

    async def test_access_code_email(self, monitor, service):
        _serve(service, make_email(subject=TRAVEL_SUBJECT, link=TRAVEL_LINK))

        request = await monitor.process_email_by_id("m1")

        assert request.kind is RequestKind.TRAVEL_CODE
        assert request.link == TRAVEL_LINK
        assert _modify_bodies(service) == [MOVED]

    @pytest.mark.parametrize(
        "subject",
        [
            "Confirmation: Your Netflix Household has been confirmed",
            "A new device is using your account",
        ],
    )
    async def test_other_netflix_email_is_marked_processed(self, monitor, service, subject):
        _serve(service, make_email(subject=subject))

        assert await monitor.process_email_by_id("m1") is None
        assert _modify_bodies(service) == [MOVED]

    @pytest.mark.parametrize(
        "sender",
        ['"info@account.netflix.com" <attacker@example.com>', "attacker@example.com", ""],
    )
    async def test_email_not_from_netflix_is_left_unread(self, monitor, service, sender):
        _serve(service, make_email(sender=sender))

        assert await monitor.process_email_by_id("m1") is None
        service.users().messages().modify.assert_not_called()

    @pytest.mark.parametrize(
        "raw",
        [
            make_email(link="https://www.netflix.com/somewhere-else"),
            make_email(html=""),
            make_email(html="<p>Sorry, this link has expired</p>"),
        ],
        ids=["no-link", "no-html", "expired"],
    )
    async def test_handled_email_without_usable_link_is_still_marked(self, monitor, service, raw):
        _serve(service, raw)

        assert await monitor.process_email_by_id("m1") is None
        assert _modify_bodies(service) == [MOVED]

    async def test_missing_email(self, monitor, service):
        service.users().messages().get().execute.side_effect = _http_error(404)
        assert await monitor.process_email_by_id("m1") is None
        service.users().messages().modify.assert_not_called()

    async def test_parse_error_returns_none(self, monitor, service):
        _serve(service, make_email())
        monitor.email_processor.parse_request = MagicMock(side_effect=ValueError("bad"))
        assert await monitor.process_email_by_id("m1") is None

    async def test_link_token_is_not_logged(self, monitor, service):
        _serve(service, make_email())
        with capture_logs() as logs:
            await monitor.process_email_by_id("m1")
        assert "SECRET" not in str(logs)


class TestPolling:
    """monitor_with_polling with check_for_new_messages and sleep replaced."""

    @pytest.fixture
    def sleep(self):
        with patch("src.gmail_monitor.asyncio.sleep", new_callable=AsyncMock) as sleep:
            yield sleep

    async def _collect(self, monitor, results, limit):
        monitor.check_for_new_messages = AsyncMock(side_effect=results)
        seen = []
        async for message_id in monitor.monitor_with_polling(poll_interval=3):
            seen.append(message_id)
            if len(seen) == limit:
                monitor.stop()
        return seen

    async def test_yields_new_messages(self, monitor, sleep):
        seen = await self._collect(monitor, [None, ["m2", "m1"], ["m3"]], limit=3)
        assert seen == ["m2", "m1", "m3"]
        sleep.assert_awaited_with(3)

    async def test_transient_errors_back_off_then_recover(self, monitor, sleep):
        seen = await self._collect(monitor, [_http_error(503), TimeoutError(), ["m1"]], limit=1)
        assert seen == ["m1"]
        assert [c.args[0] for c in sleep.await_args_list][:2] == [6, 12]

    async def test_trips_after_repeated_failures(self, monitor, sleep):
        with pytest.raises(RuntimeError, match="Circuit breaker tripped"):
            await self._collect(monitor, [ConnectionError()] * 5, limit=1)

    @pytest.mark.parametrize("error", [_http_error(401), ssl.SSLError("bad cert")])
    async def test_fatal_error_stops_immediately(self, monitor, sleep, error):
        with pytest.raises(type(error)):
            await self._collect(monitor, [error], limit=1)
        sleep.assert_not_awaited()


class TestCircuitBreaker:
    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (_http_error(401), ("auth_error", True)),
            (_http_error(403), ("auth_error", True)),
            (_http_error(503), ("transient_http", False)),
            (_http_error(400), ("unknown_http", False)),
            (ssl.SSLError(), ("ssl_error", True)),
            (KeyboardInterrupt(), ("fatal", True)),
            (TimeoutError(), ("timeout", False)),
            (ConnectionError(), ("network_error", False)),
            (ValueError(), ("unexpected", False)),
        ],
    )
    def test_classify_error(self, error, expected):
        assert CircuitBreaker.classify_error(error) == expected

    def test_backoff_doubles_and_trips(self):
        breaker = CircuitBreaker(max_failures=3, base_interval=3, max_backoff=10)
        for _ in range(3):
            breaker.record_failure()
        assert breaker.get_backoff() == 10
        assert breaker.is_tripped()
        breaker.reset()
        assert breaker.get_backoff() == 3
        assert not breaker.is_tripped()
