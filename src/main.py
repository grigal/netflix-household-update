"""Main application entry point."""

import asyncio
import signal
import sys
import time
from typing import Optional

import structlog

from .browser import BrowserPool
from .config import Settings, load_settings
from .gmail_monitor import GmailMonitor
from .metrics import get_metrics
from .notifier import SlackNotifier, format_code_message, format_failure_message
from .parsers import NetflixRequest, RequestKind, redact_url
from .protocols import BrowserPoolProtocol, EmailMonitorProtocol, NotifierProtocol
from .timing_report import TimingReportProcessor

logger = structlog.get_logger(__name__)


class NetflixHouseholdUpdater:
    """Main application orchestrator."""

    def __init__(
        self,
        settings: Settings,
        email_monitor: Optional[EmailMonitorProtocol] = None,
        browser_pool: Optional[BrowserPoolProtocol] = None,
        notifier: Optional[NotifierProtocol] = None,
    ):
        """Initialize application with dependency injection.

        Args:
            settings: Application settings
            email_monitor: Email monitoring component (optional, creates default if None)
            browser_pool: Browser verification component (optional, creates default if None)
            notifier: Sends access codes to Slack (optional, creates default if None)
        """
        self.settings = settings

        # Initialize Gmail API monitor
        self.email_monitor = email_monitor or GmailMonitor(settings)

        self.browser_pool = browser_pool or BrowserPool(settings, pool_size=1)
        self.notifier = notifier or SlackNotifier.from_settings(settings)
        self._shutdown_event = asyncio.Event()
        self._worker_tasks: set[asyncio.Task] = set()  # Track all worker tasks
        # Two-queue architecture for maximum parallelism
        self._email_queue: asyncio.Queue[str] = asyncio.Queue()
        self._link_queue: asyncio.Queue[NetflixRequest] = asyncio.Queue()

    async def initialize(self) -> None:
        """Initialize all components."""
        logger.info("initializing_application")

        await self.browser_pool.initialize()
        await self.email_monitor.connect()

        logger.info("application_initialized")

    async def cleanup(self) -> None:
        """Clean up all resources."""
        logger.info("cleaning_up_application")

        self.email_monitor.stop()
        await self.email_monitor.disconnect()
        await self.browser_pool.cleanup()

        logger.info("application_cleaned_up")

    async def _email_monitoring_loop(self) -> None:
        """Continuously monitor for new email notifications using Gmail API polling."""
        logger.info("starting_email_monitoring_loop", poll_interval=self.settings.gmail_poll_interval_seconds)
        metrics = get_metrics()
        detection_start_time = time.time()

        try:
            # Monitor using Gmail API polling
            async for email_id in self.email_monitor.monitor_with_polling(
                poll_interval=self.settings.gmail_poll_interval_seconds
            ):
                if self._shutdown_event.is_set():
                    break

                # Track detection timing
                detection_time = time.time()
                time_since_start = detection_time - detection_start_time

                # Queue the email ID for processing (non-blocking)
                notification_timestamp = time.time()
                logger.info("email_notification_received",
                           email_id=email_id,
                           notification_timestamp=notification_timestamp,
                           time_since_start_seconds=round(time_since_start, 3))
                await self._email_queue.put(email_id)

                # Track queue depth
                metrics.record_queue_depth("email", self._email_queue.qsize())

                # Reset timer for next iteration
                detection_start_time = time.time()

        except asyncio.CancelledError:
            logger.info("email_monitoring_cancelled")
        except Exception as e:
            logger.error("email_monitoring_error", error=str(e), exc_info=True)
            raise

    async def _email_processing_loop(self) -> None:
        """Continuously process emails from the email queue.

        This loop fetches emails by ID, extracts verification links,
        and queues them for verification without blocking.
        """
        logger.info("starting_email_processing_loop")
        metrics = get_metrics()

        try:
            while True:  # Loop until cancelled - no polling needed
                # Wait for email ID from monitoring loop (blocks until available or cancelled)
                email_id = await self._email_queue.get()

                try:
                    logger.info("processing_email_by_id", email_id=email_id)
                    start_time = time.time()

                    # Fetch and process the email
                    request = await self.email_monitor.process_email_by_id(email_id)

                    # Track timing
                    duration = time.time() - start_time
                    metrics.record_email_fetch(duration)

                    if request:
                        # Queue the verification link
                        await self._link_queue.put(request)
                        logger.info("link_extracted_from_email",
                                   email_id=email_id,
                                   kind=request.kind.value,
                                   link=redact_url(request.link),
                                   email_processing_seconds=round(duration, 2))

                        # Track link queue depth
                        metrics.record_queue_depth("link", self._link_queue.qsize())
                    else:
                        logger.info("email_processing_completed",
                                   email_id=email_id,
                                   duration_seconds=round(duration, 2),
                                   link_found=False)

                finally:
                    # Always mark task done, even if processing failed
                    self._email_queue.task_done()

        except asyncio.CancelledError:
            logger.info("email_processing_cancelled")
            raise  # Re-raise to propagate cancellation
        except Exception as e:
            logger.error("email_processing_error", error=str(e), exc_info=True)
            raise

    async def _link_processing_loop(self) -> None:
        """Continuously process verification links from the link queue.

        This loop handles browser automation for Netflix verification
        independently of email processing.
        """
        logger.info("starting_link_processing_loop")
        metrics = get_metrics()

        try:
            while True:  # Loop until cancelled - no polling needed
                # Wait for verification link from email processing loop
                request = await self._link_queue.get()
                link = request.link

                try:
                    logger.info("processing_verification_link",
                               kind=request.kind.value,
                               link=redact_url(link))
                    start_time = time.time()
                    success = False

                    try:
                        if request.kind is RequestKind.TRAVEL_CODE:
                            success = await self._send_travel_code(request)
                        else:
                            success = await self.browser_pool.process_link(link)
                    except Exception as e:
                        logger.error("link_processing_failed", link=redact_url(link), error=str(e), exc_info=True)

                    # Track timing and result
                    duration = time.time() - start_time
                    verification_timestamp = time.time()
                    metrics.record_verification(duration, success)
                    logger.info("end_to_end_verification_completed",
                               link=redact_url(link),
                               verification_timestamp=verification_timestamp,
                               verification_seconds=round(duration, 2),
                               success=success)

                finally:
                    # Always mark task done, even if processing failed
                    self._link_queue.task_done()

        except asyncio.CancelledError:
            logger.info("link_processing_cancelled")
            raise  # Re-raise to propagate cancellation
        except Exception as e:
            logger.error("link_processing_error", error=str(e), exc_info=True)
            raise

    async def _send_travel_code(self, request: NetflixRequest) -> bool:
        """Read a temporary access code and post it (or the failure) to Slack.

        Args:
            request: Access code request from the email

        Returns:
            True if the code was read and delivered to Slack
        """
        result = await self.browser_pool.get_travel_code(request.link)

        if result.code:
            text = format_code_message(request, result.code, issued_at=time.time())
        else:
            text = format_failure_message(request, result.error)

        sent = await self.notifier.send(text)
        logger.info(
            "travel_code_request_handled",
            profile=request.requester.profile if request.requester else None,
            code_found=result.code is not None,
            error=result.error,
            slack_sent=sent,
        )
        return result.code is not None and sent

    async def run_workers(self, link_workers: int = 1) -> None:
        """Run application using Gmail API polling with dual-queue concurrent processing.

        Args:
            link_workers: Number of concurrent link processing workers (default: 1)

        Runs multiple independent loops:
        1. Email monitoring - polls Gmail API for new emails
        2. Email processing - fetches emails by ID, extracts links
        3. Link processing - handles browser verification (configurable workers)

        This two-queue architecture allows:
        - Gmail polling runs continuously without blocking
        - Email processing doesn't block link verification
        - Multiple link workers enable parallel verification
        """
        logger.info("starting_application_with_gmail_polling")
        logger.info("architecture", mode="dual_queue_concurrent_processing",
                   email_queue_workers=1, link_queue_workers=link_workers)

        try:
            # Use TaskGroup for structured concurrency (Python 3.11+)
            # All tasks are automatically cancelled if any one fails
            async with asyncio.TaskGroup() as tg:
                # Create email monitoring task
                tg.create_task(self._email_monitoring_loop(), name="email_monitor")

                # Create email processing task
                tg.create_task(self._email_processing_loop(), name="email_processor")

                # Create configurable number of link processing workers
                for i in range(link_workers):
                    tg.create_task(
                        self._link_processing_loop(),
                        name=f"link_processor_{i+1}"
                    )
                    logger.debug("started_link_worker", worker_id=i+1)

                # TaskGroup automatically waits for all tasks and handles cancellation

        except* asyncio.CancelledError:
            # Exception group syntax for handling multiple cancellations
            logger.info("application_cancelled")
        except* Exception as eg:
            # Handle exception groups from TaskGroup
            for exc in eg.exceptions:
                logger.error("worker_error", error=str(exc), exc_info=exc)
            raise
        finally:
            # Print performance metrics
            metrics = get_metrics()
            metrics.print_summary()
            metrics.log_summary()

    async def run(self) -> None:
        """Run application using Gmail API polling with dual-queue architecture."""
        await self.initialize()

        try:
            logger.info("using_gmail_api_polling")
            await self.run_workers()

        finally:
            await self.cleanup()

    def shutdown(self) -> None:
        """Signal shutdown and cancel all worker tasks.

        Modern approach: cancels tasks directly instead of polling shutdown flags.
        This provides instant shutdown response.
        """
        logger.info("shutdown_requested")
        self._shutdown_event.set()

        # Cancel all worker tasks for instant shutdown
        for task in self._worker_tasks:
            if not task.done():
                task.cancel()
                logger.debug("cancelled_worker_task", task_name=task.get_name())


def setup_logging(settings: Settings) -> None:
    """Configure structured logging.

    Args:
        settings: Application settings
    """
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso"),
            TimingReportProcessor(),  # Auto-generate timing reports from logs
            structlog.dev.ConsoleRenderer() if sys.stderr.isatty() else structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(settings.logging_level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )


def setup_signal_handlers(app: NetflixHouseholdUpdater) -> None:
    """Setup signal handlers for graceful shutdown.

    Args:
        app: Application instance
    """

    def signal_handler(sig: int, frame: Optional[object]) -> None:
        """Handle shutdown signals."""
        logger.info("received_signal", signal=sig)
        app.shutdown()

    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)


async def async_main() -> None:
    """Async main entry point."""

    settings = load_settings()
    setup_logging(settings)

    logger.info(
        "netflix_household_updater_starting",
        version="2.0.0",
        email_monitor_mode="gmail_api",
        poll_interval_seconds=settings.gmail_poll_interval_seconds,
    )

    app = NetflixHouseholdUpdater(settings)
    setup_signal_handlers(app)

    try:
        await app.run()
    except KeyboardInterrupt:
        logger.info("keyboard_interrupt_received")
    except Exception as e:
        logger.critical("unhandled_exception", error=str(e), exc_info=True)
        sys.exit(1)

    logger.info("netflix_household_updater_stopped")


def main() -> None:
    """Main entry point for command-line execution."""
    try:
        asyncio.run(async_main())
    except KeyboardInterrupt:
        pass  # Already logged in async_main
    except Exception as e:
        print(f"Fatal error: {e}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
