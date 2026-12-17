"""Unit tests for the Gmail API monitor.

The Gmail service is replaced by a MagicMock, so no network or OAuth is needed.
"""

import base64
from unittest.mock import MagicMock

import pytest
from googleapiclient.errors import HttpError

from src.config import Settings
from src.gmail_monitor import CircuitBreaker, GmailMonitor
from src.parsers import RequestKind

LINK = "https://www.netflix.com/account/update-primary-location?nftoken=SECRET&lkid=X"

HOUSEHOLD_EMAIL = (
    "From: Netflix <info@account.netflix.com>\r\n"
    "Subject: Important: How to update your Netflix Household\r\n"
    "Content-Type: text/html; charset=utf-8\r\n"
    "\r\n"
    f'<html><body><a href="{LINK}">Yes, This Was Me</a></body></html>'
).encode()


@pytest.fixture
def settings():
    return Settings(netflix_user="user@example.com", netflix_pass="pw", _env_file=None)


@pytest.fixture
def service():
    return MagicMock()


@pytest.fixture
def monitor(settings, service):
    m = GmailMonitor(settings)
    m.service = service
    m._move_to_label_id = "Label_1"
    return m


def _list_returns(service, *responses):
    service.users().messages().list().execute.side_effect = list(responses)


def _http_error(status):
    resp = MagicMock(status=status, reason="err")
    return HttpError(resp, b"{}")


class TestSearchQuery:
    def test_single_sender_unread_excluding_label(self, monitor):
        assert monitor._build_search_query() == (
            "from:info@account.netflix.com is:unread -label:Netflix"
        )

    def test_multiple_senders_without_label(self, settings, service):
        settings.sender_emails = ["a@netflix.com", "b@netflix.com"]
        settings.move_emails_to_mailbox = False
        m = GmailMonitor(settings)
        assert m._build_search_query() == "(from:a@netflix.com OR from:b@netflix.com) is:unread"


class TestCheckForNewMessages:
    async def test_requires_connection(self, settings):
        with pytest.raises(RuntimeError):
            await GmailMonitor(settings).check_for_new_messages()

    async def test_empty_inbox(self, monitor, service):
        _list_returns(service, {})
        assert await monitor.check_for_new_messages() is None

    async def test_returns_unseen_messages_newest_first(self, monitor, service):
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
        service.users().messages().list().execute.side_effect = _http_error(500)
        assert await monitor.check_for_new_messages() is None


class TestProcessEmail:
    def _serve(self, service, raw):
        service.users().messages().get().execute.return_value = {
            "raw": base64.urlsafe_b64encode(raw).decode()
        }

    async def test_extracts_link_and_marks_processed(self, monitor, service):
        self._serve(service, HOUSEHOLD_EMAIL)

        request = await monitor.process_email_by_id("m1")
        assert request.kind is RequestKind.HOUSEHOLD
        assert request.link == LINK

        bodies = [c.kwargs["body"] for c in service.users().messages().modify.call_args_list]
        assert {"removeLabelIds": ["UNREAD"]} in bodies
        assert {"addLabelIds": ["Label_1"]} in bodies

    async def test_other_netflix_email_is_marked_processed(self, monitor, service):
        raw = HOUSEHOLD_EMAIL.replace(
            b"Important: How to update your Netflix Household",
            b"Confirmation: Your Netflix Household has been confirmed",
        )
        self._serve(service, raw)

        assert await monitor.process_email_by_id("m1") is None
        bodies = [c.kwargs["body"] for c in service.users().messages().modify.call_args_list]
        assert {"removeLabelIds": ["UNREAD"]} in bodies
        assert {"addLabelIds": ["Label_1"]} in bodies

    async def test_spoofed_sender_is_left_unread(self, monitor, service):
        raw = HOUSEHOLD_EMAIL.replace(
            b"From: Netflix <info@account.netflix.com>",
            b'From: "info@account.netflix.com" <attacker@example.com>',
        )
        self._serve(service, raw)

        assert await monitor.process_email_by_id("m1") is None
        assert not service.users().messages().modify.called

    async def test_handled_email_without_link_is_still_marked(self, monitor, service):
        raw = HOUSEHOLD_EMAIL.replace(b"update-primary-location", b"somewhere-else")
        self._serve(service, raw)

        assert await monitor.process_email_by_id("m1") is None
        assert service.users().messages().modify.called

    async def test_link_token_is_not_logged(self, monitor, service, capsys):
        self._serve(service, HOUSEHOLD_EMAIL)
        await monitor.process_email_by_id("m1")
        assert "SECRET" not in capsys.readouterr().out


class TestCircuitBreaker:
    @pytest.mark.parametrize(
        ("error", "expected"),
        [
            (_http_error(401), ("auth_error", True)),
            (_http_error(503), ("transient_http", False)),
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
