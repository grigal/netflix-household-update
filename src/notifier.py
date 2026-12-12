"""Slack notifications for Netflix temporary access codes."""

import asyncio
import json
import urllib.request
from typing import Optional

import structlog

from .config import Settings
from .parsers import NetflixRequest

logger = structlog.get_logger(__name__)

# Netflix: "This code expires after 15 minutes." (counted from when the page shows it)
CODE_VALIDITY_SECONDS = 15 * 60

FAILURE_REASONS = {
    "link_expired": "the link had already expired",
    "login_failed": "Netflix login failed (it may be asking for extra verification)",
    "code_not_found": "the code wasn't on the page",
    "browser_error": "the browser hit an error",
}


def _escape(text: str) -> str:
    """Escape the characters Slack treats as markup."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _requester_line(request: NetflixRequest) -> str:
    requester = request.requester
    if requester is None:
        return "Requested by an unknown profile"
    parts = [requester.profile]
    if requester.device:
        parts.append(requester.device)
    return " · ".join(_escape(part) for part in parts)


def format_code_message(request: NetflixRequest, code: str, issued_at: float) -> str:
    """Slack message carrying the code.

    Args:
        request: The access code request
        code: Code read from the Netflix page
        issued_at: Epoch seconds when the page showed the code

    Returns:
        Slack mrkdwn text
    """
    expires = int(issued_at) + CODE_VALIDITY_SECONDS
    # <!date^...> renders in each Slack reader's own timezone
    return (
        f":key: Netflix code: *{code}*\n"
        f"{_requester_line(request)} · expires <!date^{expires}^{{time}}|in 15 min>"
    )


def format_failure_message(request: NetflixRequest, error: Optional[str]) -> str:
    """Slack message for a request whose code couldn't be read.

    Args:
        request: The access code request
        error: Failure reason from the browser

    Returns:
        Slack mrkdwn text
    """
    reason = FAILURE_REASONS.get(error or "", "something went wrong")
    return (
        f":warning: Netflix code request from {_requester_line(request)}: "
        f"couldn't get the code, {reason}. Open the email to get it manually."
    )


class SlackNotifier:
    """Posts messages to a Slack incoming webhook."""

    def __init__(self, webhook_url: Optional[str]):
        """Initialize notifier.

        Args:
            webhook_url: Incoming webhook URL; None or empty disables sending
        """
        self._webhook_url = webhook_url or None

    @classmethod
    def from_settings(cls, settings: Settings) -> "SlackNotifier":
        url = settings.slack_webhook_url
        return cls(url.get_secret_value() if url else None)

    async def send(self, text: str) -> bool:
        """Post a message.

        Args:
            text: Slack mrkdwn text

        Returns:
            True if Slack accepted the message
        """
        if not self._webhook_url:
            logger.warning("slack_not_configured", hint="Set SLACK_WEBHOOK_URL")
            return False

        loop = asyncio.get_running_loop()
        try:
            ok = await loop.run_in_executor(None, self._post, text)
        except Exception as e:
            # str(e) never contains the webhook URL
            logger.error("slack_send_failed", error=str(e))
            return False

        logger.info("slack_message_sent", ok=ok)
        return ok

    def _post(self, text: str) -> bool:
        request = urllib.request.Request(
            self._webhook_url,
            data=json.dumps({"text": text}).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status == 200
