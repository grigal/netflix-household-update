"""Email and HTML parsing utilities."""

import email
import re
from dataclasses import dataclass
from email.message import Message
from email.utils import parseaddr, parsedate_to_datetime
from enum import Enum
from typing import Optional
from urllib.parse import urlparse, urlsplit, urlunsplit

import structlog
from bs4 import BeautifulSoup

logger = structlog.get_logger(__name__)


def redact_url(url: str) -> str:
    """Drop the query string so one-time tokens (nftoken) are not logged."""
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


HOUSEHOLD_SUBJECT = "Important: How to update your Netflix Household"
TRAVEL_CODE_SUBJECT = "Your Netflix temporary access code"

# "Requested by Monika from a Apple iPhone 17 at December 12th, 8:56 PM GMT+2"
_REQUESTER_RE = re.compile(r"Requested by (?P<profile>.+?) from an? (?P<device>.+?) at (?P<time>.+)")


class RequestKind(str, Enum):
    """Kinds of Netflix emails the updater acts on."""

    HOUSEHOLD = "household"
    TRAVEL_CODE = "travel_code"


@dataclass(frozen=True)
class Requester:
    """Who asked for a temporary access code, as stated in the email."""

    profile: str
    device: Optional[str] = None
    requested_at: Optional[str] = None


@dataclass(frozen=True)
class NetflixRequest:
    """An actionable Netflix email: what to do and which link to open."""

    kind: RequestKind
    link: Optional[str]
    requester: Optional[Requester] = None
    received_at: Optional[float] = None  # epoch seconds, from the Date header


def extract_requester(html: str) -> Optional[Requester]:
    """Read the "Requested by ... from a ... at ..." line of an access code email.

    Args:
        html: HTML email content

    Returns:
        Requester, or None if the line is missing or worded differently
    """
    soup = BeautifulSoup(html, "lxml")
    node = soup.find(string=re.compile("Requested by"))
    if node is None:
        return None

    block = node.find_parent("td") or node.parent
    text = " ".join(block.get_text(" ").split())
    match = _REQUESTER_RE.search(text)
    if not match:
        logger.warning("requester_line_not_parsed", text=text[:200])
        return None

    return Requester(
        profile=match["profile"],
        device=match["device"],
        requested_at=match["time"],
    )


class EmailParser:
    """Parse IMAP email messages."""

    def __init__(self, sender_emails: list[str]):
        """Initialize parser with authorized sender addresses.

        Args:
            sender_emails: List of authorized Netflix sender email addresses
        """
        self.sender_emails = sender_emails

    def parse_raw_email(self, raw_email: bytes) -> Message:
        """Parse raw email bytes into Message object.

        Args:
            raw_email: Raw email data from IMAP fetch

        Returns:
            Parsed email message
        """
        return email.message_from_bytes(raw_email)

    def is_from_authorized_sender(self, msg: Message) -> bool:
        """Check if email is from an authorized Netflix sender.

        Args:
            msg: Parsed email message

        Returns:
            True if sender is authorized
        """
        sender_raw = msg.get("From", "")
        # Convert Header object to string if needed
        sender = str(sender_raw) if sender_raw else ""

        # Debug: log all headers
        logger.info("email_headers_debug",
                   from_header=sender,
                   subject=str(msg.get("Subject", "")),
                   all_keys=list(msg.keys())[:10])  # First 10 headers

        # Compare the actual address, so "info@account.netflix.com" in a display
        # name ("info@account.netflix.com" <attacker@example.com>) doesn't pass
        _, address = parseaddr(sender)
        is_authorized = address.lower() in {a.lower() for a in self.sender_emails}

        if is_authorized:
            logger.info("email_from_authorized_sender", sender=sender)
        else:
            logger.warning("email_from_unauthorized_sender", sender=sender)

        return is_authorized

    def is_household_update_email(self, msg: Message) -> bool:
        """Check if email is a Netflix household update email by subject.

        Args:
            msg: Parsed email message

        Returns:
            True if subject contains household update text
        """
        subject = msg.get("Subject", "")

        is_household_update = HOUSEHOLD_SUBJECT in subject

        if is_household_update:
            logger.info("email_is_household_update", subject=subject)
        else:
            logger.info("email_filtered_by_subject",
                       subject=subject,
                       reason="Not a household update email")

        return is_household_update

    def get_request_kind(self, msg: Message) -> Optional[RequestKind]:
        """Classify an email by subject.

        Args:
            msg: Parsed email message

        Returns:
            RequestKind, or None for Netflix emails the updater doesn't handle
        """
        subject = str(msg.get("Subject", ""))

        if HOUSEHOLD_SUBJECT in subject:
            kind = RequestKind.HOUSEHOLD
        elif TRAVEL_CODE_SUBJECT in subject:
            kind = RequestKind.TRAVEL_CODE
        else:
            logger.info("email_filtered_by_subject",
                       subject=subject,
                       reason="Not a household update or access code email")
            return None

        logger.info("email_classified", kind=kind.value, subject=subject)
        return kind

    def extract_html_body(self, msg: Message) -> Optional[str]:
        """Extract HTML body from multipart email.

        Args:
            msg: Parsed email message

        Returns:
            HTML content or None if not found
        """
        if msg.is_multipart():
            for part in msg.walk():
                content_type = part.get_content_type()
                if content_type == "text/html":
                    payload = part.get_payload(decode=True)
                    if payload:
                        return payload.decode(part.get_content_charset() or "utf-8", errors="ignore")
        else:
            # Single part message
            if msg.get_content_type() == "text/html":
                payload = msg.get_payload(decode=True)
                if payload:
                    return payload.decode(msg.get_content_charset() or "utf-8", errors="ignore")

        logger.warning("no_html_body_found")
        return None


class NetflixLinkExtractor:
    """Extract Netflix household verification links from HTML."""

    def __init__(self, link_patterns: list[str]):
        """Initialize extractor with URL patterns to match.

        Args:
            link_patterns: List of URL patterns to search for
        """
        self.link_patterns = link_patterns

    def is_link_expired(self, html: str) -> bool:
        """Check if email contains expired link message.

        Args:
            html: HTML email content

        Returns:
            True if link is expired, False otherwise
        """
        try:
            # Check for common expiration messages
            expiration_phrases = [
                "this link is no longer valid",
                "link is no longer valid",
                "link has expired",
                "this link has expired",
                "no longer valid"
            ]

            html_lower = html.lower()
            for phrase in expiration_phrases:
                if phrase in html_lower:
                    logger.info("expired_link_detected", phrase=phrase)
                    return True

            return False

        except Exception as e:
            logger.warning("expiration_check_failed", error=str(e))
            return False

    def extract_verification_link(self, html: str) -> Optional[str]:
        """Extract Netflix verification link from HTML email body.

        Uses BeautifulSoup for robust HTML parsing instead of regex.

        Args:
            html: HTML email content

        Returns:
            Full verification URL or None if not found
        """
        try:
            soup = BeautifulSoup(html, "lxml")

            # Find all links in the email
            for link in soup.find_all("a", href=True):
                href = link["href"]

                # Check if this matches any of our patterns
                for pattern in self.link_patterns:
                    if pattern in href:
                        verified_url = self._validate_and_clean_url(href)
                        if verified_url:
                            logger.info("netflix_link_extracted", url=redact_url(verified_url))
                            return verified_url

            logger.error("no_netflix_link_found_in_html")
            return None

        except Exception as e:
            logger.error("html_parsing_failed", error=str(e), exc_info=True)
            return None

    def _validate_and_clean_url(self, url: str) -> Optional[str]:
        """Validate and clean extracted URL.

        Args:
            url: Raw URL from email

        Returns:
            Cleaned, validated URL or None if invalid
        """
        try:
            # Remove any whitespace
            url = url.strip()

            # Ensure URL has scheme
            if not url.startswith(("http://", "https://")):
                url = f"https://{url}"

            # Parse to validate
            parsed = urlparse(url)

            # Verify it's netflix.com or a subdomain (not e.g. netflix.com.evil.example)
            host = (parsed.hostname or "").lower()
            if parsed.scheme != "https" or not (host == "netflix.com" or host.endswith(".netflix.com")):
                logger.warning("url_not_netflix_domain", url=redact_url(url))
                return None

            # Reconstruct clean URL
            clean_url = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
            if parsed.query:
                clean_url += f"?{parsed.query}"

            return clean_url

        except Exception as e:
            logger.error("url_validation_failed", url=redact_url(url), error=str(e))
            return None


class NetflixEmailProcessor:
    """High-level email processing orchestrator."""

    def __init__(
        self,
        sender_emails: list[str],
        link_patterns: list[str],
        travel_link_patterns: Optional[list[str]] = None,
    ):
        """Initialize email processor.

        Args:
            sender_emails: Authorized sender addresses
            link_patterns: URL patterns of household verification links
            travel_link_patterns: URL patterns of temporary access code links
        """
        self.email_parser = EmailParser(sender_emails)
        self.link_extractor = NetflixLinkExtractor(link_patterns)
        self.travel_link_extractor = NetflixLinkExtractor(
            travel_link_patterns or ["www.netflix.com/account/travel/verify"]
        )

    def is_from_authorized_sender(self, raw_email: bytes) -> bool:
        """Check the real sender address of a raw email.

        Args:
            raw_email: Raw email bytes from the Gmail API

        Returns:
            True if the email comes from one of the authorized senders
        """
        msg = self.email_parser.parse_raw_email(raw_email)
        return self.email_parser.is_from_authorized_sender(msg)

    def parse_request(self, raw_email: bytes) -> Optional[NetflixRequest]:
        """Turn a raw email into a NetflixRequest.

        Args:
            raw_email: Raw email bytes from the Gmail API

        Returns:
            None if the email is not one the updater handles (wrong sender or
            subject). Otherwise a NetflixRequest whose link is None when there
            is nothing to open (no HTML body, link missing or expired).
        """
        msg = self.email_parser.parse_raw_email(raw_email)

        if not self.email_parser.is_from_authorized_sender(msg):
            return None

        kind = self.email_parser.get_request_kind(msg)
        if kind is None:
            return None

        received_at = None
        try:
            received_at = parsedate_to_datetime(msg["Date"]).timestamp()
        except (TypeError, ValueError):
            pass

        html = self.email_parser.extract_html_body(msg)
        if not html:
            return NetflixRequest(kind, None, received_at=received_at)

        if kind is RequestKind.TRAVEL_CODE:
            return NetflixRequest(
                kind,
                self.travel_link_extractor.extract_verification_link(html),
                requester=extract_requester(html),
                received_at=received_at,
            )

        # Check if link is expired (saves browser automation resources)
        if self.link_extractor.is_link_expired(html):
            logger.info("skipping_expired_link")
            return NetflixRequest(kind, None, received_at=received_at)

        return NetflixRequest(
            kind,
            self.link_extractor.extract_verification_link(html),
            received_at=received_at,
        )

    def process_email(self, raw_email: bytes) -> Optional[str]:
        """Process raw email and extract the household verification link.

        Args:
            raw_email: Raw email bytes from the Gmail API

        Returns:
            Verification URL, or None for other emails or if the link is missing/expired
        """
        request = self.parse_request(raw_email)
        if request is None or request.kind is not RequestKind.HOUSEHOLD:
            return None
        return request.link
