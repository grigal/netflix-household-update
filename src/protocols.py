"""Protocol definitions for dependency injection and testing.

These protocols define the interfaces that components must implement,
allowing for easy mocking and testing without tight coupling.
"""

from typing import Protocol, AsyncIterator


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

    async def process_email_by_id(self, email_id: str) -> str | None:
        """Process email and extract verification link.

        Args:
            email_id: Email ID to process

        Returns:
            Verification link if found, None otherwise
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
