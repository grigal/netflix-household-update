"""Tests for temporary access code emails: parsing, Slack messages and delivery."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src.notifier import (
    SlackNotifier,
    format_code_message,
    format_failure_message,
)
from src.parsers import (
    NetflixEmailProcessor,
    NetflixRequest,
    Requester,
    RequestKind,
    extract_requester,
)
from tests.builders import make_settings

TRAVEL_EMAIL = (Path(__file__).parent / "fixtures" / "travel_code_email.eml").read_bytes()
TRAVEL_LINK = "https://www.netflix.com/account/travel/verify?nftoken=FAKETOKEN&messageGuid=guid-1"


@pytest.fixture
def processor():
    return NetflixEmailProcessor(
        sender_emails=["info@account.netflix.com"],
        link_patterns=["www.netflix.com/account/update-primary-location"],
        travel_link_patterns=["www.netflix.com/account/travel/verify"],
    )


class TestParseTravelEmail:
    def test_parses_kind_link_requester_and_date(self, processor):
        request = processor.parse_request(TRAVEL_EMAIL)

        assert request == NetflixRequest(
            kind=RequestKind.TRAVEL_CODE,
            link=TRAVEL_LINK,
            requester=Requester(
                profile="Monika",
                device="Apple iPhone 17",
                requested_at="December 12th, 8:56 PM GMT+2",
            ),
            received_at=1797101793.0,
        )

    def test_household_link_extraction_ignores_travel_emails(self, processor):
        assert processor.process_email(TRAVEL_EMAIL) is None

    def test_other_netflix_email_is_not_handled(self, processor):
        raw = TRAVEL_EMAIL.replace(b"Your Netflix temporary access code", b"Your monthly bill")
        assert processor.parse_request(raw) is None

    def test_requester_missing_still_yields_request(self, processor):
        raw = TRAVEL_EMAIL.replace(b"R=\nequested by", b"Asked by")
        request = processor.parse_request(raw)
        assert request.link == TRAVEL_LINK
        assert request.requester is None

    @pytest.mark.parametrize(
        ("html", "expected"),
        [
            (
                "<td>Requested by Tomas from an <b>LG TV</b> at 9 PM</td>",
                Requester("Tomas", "LG TV", "9 PM"),
            ),
            ("<td>Requested by somebody</td>", None),
            ("<p>no requester here</p>", None),
        ],
    )
    def test_extract_requester(self, html, expected):
        assert extract_requester(html) == expected


REQUEST = NetflixRequest(
    kind=RequestKind.TRAVEL_CODE,
    link=TRAVEL_LINK,
    requester=Requester("Monika", "Apple iPhone 17", "December 12th, 8:56 PM GMT+2"),
)


class TestMessages:
    def test_code_message(self):
        text = format_code_message(REQUEST, "3774", issued_at=1000.0)
        assert text == (
            ":key: Netflix code: *3774*\n"
            "Monika · Apple iPhone 17 · expires <!date^1900^{time}|in 15 min>"
        )

    def test_unknown_requester_and_escaping(self):
        unknown = NetflixRequest(RequestKind.TRAVEL_CODE, TRAVEL_LINK)
        assert "unknown profile" in format_code_message(unknown, "1234", 0)

        odd = NetflixRequest(RequestKind.TRAVEL_CODE, TRAVEL_LINK, Requester("<Kid & Co>"))
        assert "&lt;Kid &amp; Co&gt;" in format_code_message(odd, "1234", 0)

    def test_failure_message_names_reason(self):
        text = format_failure_message(REQUEST, "login_failed")
        assert text.startswith(":warning:")
        assert "Monika · Apple iPhone 17" in text
        assert "login failed" in text

    def test_messages_never_contain_link_token(self):
        assert "FAKETOKEN" not in format_code_message(REQUEST, "1234", 0)
        assert "FAKETOKEN" not in format_failure_message(REQUEST, "code_not_found")


class TestSlackNotifier:
    async def test_posts_json_to_webhook(self):
        response = MagicMock(status=200)
        response.__enter__.return_value = response
        with patch("src.notifier.urllib.request.urlopen", return_value=response) as urlopen:
            ok = await SlackNotifier("https://hooks.slack.test/x").send("hello")

        assert ok
        sent = urlopen.call_args.args[0]
        assert sent.full_url == "https://hooks.slack.test/x"
        assert json.loads(sent.data) == {"text": "hello"}

    @pytest.mark.parametrize("url", [None, ""])
    async def test_not_configured_skips_sending(self, url):
        with patch("src.notifier.urllib.request.urlopen") as urlopen:
            assert await SlackNotifier(url).send("hello") is False
        urlopen.assert_not_called()

    async def test_failure_returns_false_without_leaking_url(self, capsys):
        with patch("src.notifier.urllib.request.urlopen", side_effect=OSError("boom")):
            assert await SlackNotifier("https://hooks.slack.test/SECRET").send("x") is False
        assert "SECRET" not in capsys.readouterr().out


class TestSpoofing:
    def test_display_name_spoof_is_rejected(self, processor):
        raw = TRAVEL_EMAIL.replace(
            b"From: Netflix <info@account.netflix.com>",
            b'From: "info@account.netflix.com" <attacker@example.com>',
        )
        assert processor.parse_request(raw) is None

    def test_sender_address_match_ignores_case(self, processor):
        raw = TRAVEL_EMAIL.replace(b"info@account.netflix.com", b"Info@Account.Netflix.com")
        assert processor.parse_request(raw).link == TRAVEL_LINK

    @pytest.mark.parametrize(
        "host",
        [b"www.netflix.com.evil.example", b"evilnetflix.com", b"netflix.com@evil.example"],
    )
    def test_lookalike_link_hosts_are_rejected(self, processor, host):
        # The path still contains the expected pattern, so only the host check can stop it
        fake = b"https://" + host + b"/www.netflix.com/account/travel/verify"
        raw = TRAVEL_EMAIL.replace(b"https://www.netflix.com/account/travel/ver=\nify", fake)
        request = processor.parse_request(raw)
        assert request.link is None

    def test_plain_http_link_is_rejected(self, processor):
        raw = TRAVEL_EMAIL.replace(b"https://www.netflix.com/account/travel/ver=\nify", b"http://www.netflix.com/account/travel/verify")
        assert processor.parse_request(raw).link is None


@pytest.mark.parametrize(("url", "configured"), [(None, False), ("https://hooks.slack.test/x", True)])
async def test_notifier_from_settings(url, configured):
    notifier = SlackNotifier.from_settings(make_settings(slack_webhook_url=url))
    with patch.object(SlackNotifier, "_post", return_value=True):
        assert await notifier.send("hi") is configured
