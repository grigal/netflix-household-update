"""Gmail API email monitoring with polling."""

import asyncio
import ssl
from typing import AsyncIterator, Optional

import structlog
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from .config import Settings
from .gmail_auth import GmailAuthenticator
from .parsers import NetflixEmailProcessor, NetflixRequest, redact_url

logger = structlog.get_logger(__name__)


class CircuitBreaker:
    """Circuit breaker for Gmail API polling with exponential backoff."""

    def __init__(self, max_failures: int = 5, base_interval: int = 3, max_backoff: int = 60):
        self.max_failures = max_failures
        self.base_interval = base_interval
        self.max_backoff = max_backoff
        self.consecutive_failures = 0
        self.current_backoff = base_interval

    def reset(self) -> None:
        """Reset circuit breaker after successful operation."""
        self.consecutive_failures = 0
        self.current_backoff = self.base_interval

    def record_failure(self) -> None:
        """Record a failure and increase backoff."""
        self.consecutive_failures += 1
        self.current_backoff = min(self.current_backoff * 2, self.max_backoff)

    def is_tripped(self) -> bool:
        """Check if circuit breaker has tripped."""
        return self.consecutive_failures >= self.max_failures

    def get_backoff(self) -> int:
        """Get current backoff delay in seconds."""
        return self.current_backoff

    @staticmethod
    def classify_error(error: Exception) -> tuple[str, bool]:
        """Classify error as fatal or transient.

        Returns:
            Tuple of (error_type, is_fatal)
        """
        # Fatal errors - stop immediately
        if isinstance(error, (KeyboardInterrupt, SystemExit, asyncio.CancelledError)):
            return ("fatal", True)

        # SSL errors - fatal (configuration/environment issue, not transient)
        if isinstance(error, ssl.SSLError):
            return ("ssl_error", True)

        # HTTP errors - check status code
        if isinstance(error, HttpError):
            status = error.resp.status if hasattr(error, 'resp') else None
            if status in (401, 403):
                return ("auth_error", True)
            elif status in (429, 500, 502, 503, 504):
                return ("transient_http", False)
            else:
                return ("unknown_http", False)

        # Timeout errors - transient
        if isinstance(error, (asyncio.TimeoutError, TimeoutError)):
            return ("timeout", False)

        # Network connection errors - transient (but SSL errors handled above)
        if isinstance(error, (OSError, ConnectionError)):
            return ("network_error", False)

        # Unknown errors - treat as transient but log
        return ("unexpected", False)


class GmailMonitor:
    """Gmail API email monitor with polling."""

    def __init__(self, settings: Settings):
        """Initialize Gmail monitor.

        Args:
            settings: Application settings
        """
        self.settings = settings
        self.authenticator = GmailAuthenticator()
        self.service = None
        self.email_processor = NetflixEmailProcessor(
            sender_emails=settings.sender_emails,
            link_patterns=settings.netflix_link_patterns,
            travel_link_patterns=settings.travel_link_patterns,
        )
        self._last_message_id: Optional[str] = None
        self._running = False
        self._move_to_label_id: Optional[str] = None  # Cached label ID for move_to_mailbox_name

    async def _execute_gmail_api(self, func):
        """Execute Gmail API call in thread pool to avoid blocking.

        Args:
            func: Callable that returns a Gmail API request

        Returns:
            API response
        """
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(None, lambda: func().execute())

    async def connect(self) -> None:
        """Authenticate and build Gmail API service."""
        logger.info("authenticating_gmail_api")

        # IMPORTANT: Disable SSL verification FIRST, before any network calls
        if self.settings.gmail_disable_ssl_verify:
            logger.warning(
                "ssl_verification_disabled",
                warning="SSL verification is DISABLED - this is insecure and should only be used for debugging"
            )
            # Disable SSL verification globally (ONLY for debugging)
            # This MUST happen before OAuth flow or any API calls
            ssl._create_default_https_context = ssl._create_unverified_context

        # Fix SSL certificate path for Windows - point to certifi bundle
        import os
        if not self.settings.gmail_disable_ssl_verify:
            try:
                import certifi
                os.environ['SSL_CERT_FILE'] = certifi.where()
                logger.info("ssl_cert_path_configured", cert_path=certifi.where())
            except ImportError:
                logger.warning("certifi_not_installed", warning="Install certifi for proper SSL verification")

        # Log SSL/environment diagnostics
        import platform
        import sys
        logger.info(
            "ssl_environment_info",
            python_version=sys.version,
            platform=platform.platform(),
            ssl_version=ssl.OPENSSL_VERSION,
            default_verify_paths=ssl.get_default_verify_paths()._asdict(),
            ssl_verify_disabled=self.settings.gmail_disable_ssl_verify,
        )

        # Run OAuth flow in executor (blocking operation)
        loop = asyncio.get_running_loop()
        creds = await loop.run_in_executor(None, self.authenticator.get_credentials)

        # Build Gmail API service in executor (blocking operation)
        self.service = await loop.run_in_executor(
            None,
            lambda: build('gmail', 'v1', credentials=creds)
        )

        logger.info("gmail_api_connected")

        # Lookup or create the move-to label if email moving is enabled
        if self.settings.move_emails_to_mailbox:
            self._move_to_label_id = await self._get_or_create_label(self.settings.move_to_mailbox_name)
            if self._move_to_label_id:
                logger.info("label_cached_for_email_moving",
                           label_name=self.settings.move_to_mailbox_name,
                           label_id=self._move_to_label_id)
            else:
                logger.warning("label_lookup_failed",
                              label_name=self.settings.move_to_mailbox_name,
                              warning="Emails will be marked as read but not moved")

    async def disconnect(self) -> None:
        """Disconnect from Gmail API."""
        self._running = False
        self.service = None
        logger.info("gmail_api_disconnected")

    def _build_search_query(self) -> str:
        """Build Gmail search query for authorized senders.

        Returns:
            Gmail search query string
        """
        senders = self.settings.sender_emails

        # Build sender query
        if len(senders) == 1:
            sender_query = f'from:{senders[0]}'
        else:
            # Multiple senders: OR syntax
            or_parts = ' OR '.join(f'from:{sender}' for sender in senders)
            sender_query = f'({or_parts})'

        # Only look for unread emails (we mark as read after processing)
        # This prevents reprocessing the same emails
        base_query = f'{sender_query} is:unread'

        # Also exclude emails that already have the processed label (belt and suspenders)
        if self.settings.move_emails_to_mailbox:
            label_name = self.settings.move_to_mailbox_name
            return f'{base_query} -label:{label_name}'

        return base_query

    async def check_for_new_messages(self) -> Optional[list[str]]:
        """Check for new messages from authorized senders.

        Returns:
            List of new message IDs, or None if no new messages
        """
        if not self.service:
            raise RuntimeError("Gmail API service not connected")

        # Build query
        query = self._build_search_query()
        logger.debug("checking_for_new_messages", query=query)
        loop = asyncio.get_running_loop()
        try:
            # Call Gmail API (blocking, run in executor)
            # No explicit timeout - Gmail client library has built-in timeouts
            # Circuit breaker will handle persistent failures
            results = await loop.run_in_executor(
                None,
                lambda: self.service.users().messages().list(
                    userId='me',
                    q=query,
                    maxResults=10
                ).execute()
            )

        except ssl.SSLError as e:
            # SSL errors indicate protocol/network issues - don't retry, let circuit breaker handle

            # Extract detailed SSL error information
            import os
            ssl_context_info = {}
            try:
                # Get SSL error details
                if hasattr(e, 'reason'):
                    ssl_context_info['ssl_reason'] = str(e.reason)
                if hasattr(e, 'library'):
                    ssl_context_info['ssl_library'] = str(e.library)
                if hasattr(e, 'errno'):
                    ssl_context_info['ssl_errno'] = e.errno

                # Check for proxy environment variables
                ssl_context_info['http_proxy'] = os.environ.get('HTTP_PROXY') or os.environ.get('http_proxy')
                ssl_context_info['https_proxy'] = os.environ.get('HTTPS_PROXY') or os.environ.get('https_proxy')
                ssl_context_info['no_proxy'] = os.environ.get('NO_PROXY') or os.environ.get('no_proxy')

                # Check certificate paths
                ssl_context_info['ssl_cert_file'] = os.environ.get('SSL_CERT_FILE')
                ssl_context_info['ssl_cert_dir'] = os.environ.get('SSL_CERT_DIR')

            except Exception as debug_err:
                ssl_context_info['debug_error'] = str(debug_err)

            logger.error(
                "gmail_api_ssl_error",
                error=str(e),
                error_type=type(e).__name__,
                error_details=repr(e),
                ssl_context=ssl_context_info,
                suggestion="Check network/proxy settings or SSL/TLS configuration",
                exc_info=True
            )
            # Re-raise to trigger circuit breaker in monitor loop
            raise

        except (OSError, ConnectionError) as e:
            # Connection errors - try to reconnect once
            logger.warning("connection_error_reconnecting", error=str(e))
            try:
                # Recreate the service with fresh credentials
                creds = await loop.run_in_executor(None, self.authenticator.get_credentials)
                # Build service in executor to avoid blocking
                self.service = await loop.run_in_executor(
                    None,
                    lambda: build('gmail', 'v1', credentials=creds)
                )
                logger.info("gmail_api_reconnected")

                # Retry the request once (no explicit timeout)
                results = await loop.run_in_executor(
                    None,
                    lambda: self.service.users().messages().list(
                        userId='me',
                        q=query,
                        maxResults=10
                    ).execute()
                )
            except Exception as retry_error:
                logger.error("reconnect_failed", error=str(retry_error), exc_info=True)
                return None

        except HttpError as e:
            logger.error("gmail_api_error", error=str(e), status=e.resp.status)
            return None
        except Exception as e:
            logger.error("check_messages_failed", error=str(e), exc_info=True)
            return None

        # Process results
        messages = results.get('messages', [])

        if not messages:
            logger.debug("no_messages_from_senders")
            return None

        # Get the most recent message ID
        latest_message_id = messages[0]['id']

        # Check if we've seen this message before
        if self._last_message_id == latest_message_id:
            logger.debug("no_new_messages")
            return None

        # Find all new messages (from latest to last seen)
        new_message_ids = []
        for msg in messages:
            msg_id = msg['id']
            if msg_id == self._last_message_id:
                break
            new_message_ids.append(msg_id)

        if new_message_ids:
            logger.info("new_messages_detected", count=len(new_message_ids))
            self._last_message_id = latest_message_id
            return new_message_ids

        # First run - set last seen but don't process
        if self._last_message_id is None:
            logger.info("first_run_setting_baseline", message_id=latest_message_id)
            self._last_message_id = latest_message_id
            return None

        return None

    async def fetch_email_by_id(self, message_id: str) -> Optional[tuple[str, bytes]]:
        """Fetch email content by message ID.

        Args:
            message_id: Gmail message ID

        Returns:
            Tuple of (message_id, raw_email_data) or None if not found
        """
        if not self.service:
            raise RuntimeError("Gmail API service not connected")

        try:
            logger.debug("fetching_email_by_id", message_id=message_id)

            # Fetch full message in RFC822 format (blocking)
            loop = asyncio.get_running_loop()
            message = await loop.run_in_executor(
                None,
                lambda: self.service.users().messages().get(
                    userId='me',
                    id=message_id,
                    format='raw'
                ).execute()
            )

            # Decode base64url encoded raw message
            import base64
            raw_email = base64.urlsafe_b64decode(message['raw'])

            return (message_id, raw_email)

        except HttpError as e:
            logger.error("fetch_email_failed", message_id=message_id, error=str(e))
            return None
        except Exception as e:
            logger.error("fetch_email_error", message_id=message_id, error=str(e), exc_info=True)
            return None

    async def mark_email_as_processed(self, message_id: str) -> None:
        """Mark email as read and apply label (Gmail equivalent of IMAP move).

        Args:
            message_id: Gmail message ID to mark as processed
        """
        if not self.service:
            raise RuntimeError("Gmail API service not connected")

        try:
            # Mark as read (remove UNREAD label)
            await self._execute_gmail_api(
                lambda: self.service.users().messages().modify(
                    userId='me',
                    id=message_id,
                    body={'removeLabelIds': ['UNREAD']}
                )
            )

            if self.settings.move_emails_to_mailbox and self._move_to_label_id:
                # Apply cached label
                await self._execute_gmail_api(
                    lambda: self.service.users().messages().modify(
                        userId='me',
                        id=message_id,
                        body={'addLabelIds': [self._move_to_label_id]}
                    )
                )
                logger.debug("email_processed_and_labeled",
                            message_id=message_id,
                            label=self.settings.move_to_mailbox_name)
            else:
                logger.debug("email_marked_as_read", message_id=message_id)

        except HttpError as e:
            logger.error("mark_email_failed", message_id=message_id, error=str(e))
        except Exception as e:
            logger.error("mark_email_error", message_id=message_id, error=str(e), exc_info=True)

    async def _get_or_create_label(self, label_name: str) -> Optional[str]:
        """Get or create a Gmail label.

        Args:
            label_name: Label name to get or create

        Returns:
            Label ID or None if failed
        """
        if not self.service:
            return None

        try:
            loop = asyncio.get_running_loop()

            # List all labels
            results = await loop.run_in_executor(
                None,
                lambda: self.service.users().labels().list(userId='me').execute()
            )

            labels = results.get('labels', [])

            # Check if label exists
            for label in labels:
                if label['name'] == label_name:
                    return label['id']

            # Create label if it doesn't exist
            logger.info("creating_gmail_label", label_name=label_name)
            label_object = {
                'name': label_name,
                'messageListVisibility': 'show',
                'labelListVisibility': 'labelShow'
            }

            created_label = await loop.run_in_executor(
                None,
                lambda: self.service.users().labels().create(
                    userId='me',
                    body=label_object
                ).execute()
            )

            return created_label['id']

        except HttpError as e:
            logger.error("label_operation_failed", error=str(e))
            return None
        except Exception as e:
            logger.error("label_operation_error", error=str(e), exc_info=True)
            return None

    async def process_email_by_id(self, message_id: str) -> Optional[NetflixRequest]:
        """Process email and turn it into a request with a link to open.

        Every email from Netflix is marked as processed, including notifications
        the updater doesn't act on (e.g. "Household has been confirmed"). Emails
        that only pretend to be from Netflix are left unread.

        Args:
            message_id: Gmail message ID

        Returns:
            NetflixRequest with a link, or None if there is nothing to open
        """
        logger.info("processing_email_by_id", message_id=message_id)

        email_data = await self.fetch_email_by_id(message_id)
        if not email_data:
            logger.warning("email_not_found", message_id=message_id)
            return None

        _, raw_email = email_data

        try:
            request = self.email_processor.parse_request(raw_email)

            if request is None:
                if self.email_processor.is_from_authorized_sender(raw_email):
                    await self.mark_email_as_processed(message_id)
                    logger.info("email_not_handled_marked_processed", message_id=message_id)
                else:
                    logger.info("email_not_handled_left_unread", message_id=message_id)
                return None

            # Mark emails as processed even without a link, to prevent re-processing
            await self.mark_email_as_processed(message_id)

            if request.link:
                logger.info(
                    "verification_link_found",
                    message_id=message_id,
                    kind=request.kind.value,
                    link=redact_url(request.link),
                )
                return request

            logger.info("no_link_in_email", message_id=message_id, kind=request.kind.value)
            return None

        except Exception as e:
            logger.error("email_processing_failed", message_id=message_id, error=str(e), exc_info=True)
            return None

    async def monitor_with_polling(self, poll_interval: int = 3) -> AsyncIterator[str]:
        """Monitor for new emails using polling with circuit breaker protection.

        Args:
            poll_interval: Seconds between polls (default: 3)

        Yields:
            Message ID when new emails are detected

        Raises:
            RuntimeError: When circuit breaker trips after max consecutive failures
        """
        self._running = True
        logger.info("starting_gmail_polling_monitor", poll_interval_seconds=poll_interval)

        breaker = CircuitBreaker(max_failures=5, base_interval=poll_interval, max_backoff=60)

        try:
            while self._running:
                try:
                    # Check for new messages
                    new_message_ids = await self.check_for_new_messages()

                    if new_message_ids:
                        # Yield all messages before resetting circuit breaker
                        for message_id in new_message_ids:
                            yield message_id

                    # Success - reset circuit breaker only after all messages yielded
                    breaker.reset()
                    await asyncio.sleep(poll_interval)

                except Exception as e:
                    error_type, is_fatal = CircuitBreaker.classify_error(e)

                    # Fatal errors - stop immediately
                    if is_fatal:
                        logger.error("fatal_polling_error", error_type=error_type, error=str(e))
                        self._running = False
                        # Re-raise fatal errors to preserve stack traces
                        raise

                    # Transient errors - record and backoff
                    breaker.record_failure()
                    logger.warning(
                        "transient_polling_error",
                        error_type=error_type,
                        consecutive_failures=breaker.consecutive_failures,
                        error=str(e),
                        exc_info=(error_type == "unexpected")
                    )

                    # Check if circuit breaker tripped
                    if breaker.is_tripped():
                        logger.error(
                            "circuit_breaker_tripped",
                            error_type=error_type,
                            consecutive_failures=breaker.consecutive_failures
                        )
                        self._running = False
                        raise RuntimeError(
                            f"Circuit breaker tripped after {breaker.consecutive_failures} failures"
                        ) from e

                    # Apply backoff
                    backoff = breaker.get_backoff()
                    logger.info("applying_backoff", backoff_seconds=backoff)
                    await asyncio.sleep(backoff)

        finally:
            logger.info(
                "monitor_with_polling_exited",
                running=self._running,
                final_consecutive_failures=breaker.consecutive_failures
            )

    def stop(self) -> None:
        """Stop the polling monitor."""
        self._running = False
        logger.info("stopping_gmail_monitor")
