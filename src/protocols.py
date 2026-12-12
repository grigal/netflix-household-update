"""Protocol definitions for dependency injection and testing.

These protocols define the interfaces that components must implement,
allowing for easy mocking and testing without tight coupling.
"""

from typing import TYPE_CHECKING, AsyncIterator, Protocol

if TYPE_CHECKING:
    from .browser import TravelCodeResult
    from .parsers import NetflixRequest


class EmailMonitorProtocol(Protocol):
    """Protocol for email monitoring with Gmail API.

    Implementations detect new emails and process them to extract verification links.
    """

    async def connect(self) -> None:
        """Establish connection to email service."""
        ...

    async def disconnect(self) -> None:
        """Disconnect from email service."""
        ...

    def stop(self) -> None:
        """Stop monitoring."""
        ...

    async def monitor_with_polling(self, poll_interval: int = 3) -> AsyncIterator[str]:
        """Monitor for new emails using polling.

        Args:
            poll_interval: Seconds between polls

        Yields:
            Email ID when new emails are detected
        """
        ...

    async def process_email_by_id(self, email_id: str) -> "NetflixRequest | None":
        """Process email and turn it into a request with a link to open.

        Args:
            email_id: Email ID to process

        Returns:
            NetflixRequest if there is a link to open, None otherwise
        """
        ...


class BrowserPoolProtocol(Protocol):
    """Protocol for browser automation pool.

    Implementations handle the browser automation to verify links.
    """

    async def initialize(self) -> None:
        """Initialize browser pool."""
        ...

    async def cleanup(self) -> None:
        """Clean up browser pool resources."""
        ...

    async def process_link(self, link: str) -> bool:
        """Process a verification link.

        Args:
            link: Verification URL to process

        Returns:
            True if verification succeeded, False otherwise
        """
        ...

    async def get_travel_code(self, link: str) -> "TravelCodeResult":
        """Open a temporary access code link and read the code.

        Args:
            link: "Get Code" URL from the access code email

        Returns:
            TravelCodeResult with the code or the failure reason
        """
        ...


class NotifierProtocol(Protocol):
    """Protocol for sending messages (Slack)."""

    async def send(self, text: str) -> bool:
        """Send a message.

        Args:
            text: Message text

        Returns:
            True if the message was delivered
        """
        ...
