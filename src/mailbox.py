"""What happens to each email in Gmail: pure decisions, no API calls.

GmailMonitor fetches emails and applies these decisions, so every rule here
can be tested on its own without a Gmail service.
"""

from enum import Enum
from typing import Optional

from .parsers import NetflixRequest

UNREAD = "UNREAD"
INBOX = "INBOX"


class Disposition(str, Enum):
    """What to do with a fetched email."""

    OPEN_LINK = "open_link"  # mark processed and pass the link on to the browser
    MARK_PROCESSED = "mark_processed"  # from Netflix, but nothing to open
    LEAVE_UNREAD = "leave_unread"  # not from an authorized sender; don't touch it


def decide_disposition(request: Optional[NetflixRequest], from_authorized_sender: bool) -> Disposition:
    """Decide what to do with an email.

    Args:
        request: Parsed request, or None if the email isn't one the updater acts on
        from_authorized_sender: Whether the real sender address is authorized

    Returns:
        The disposition; emails from other senders are never touched
    """
    if not from_authorized_sender:
        return Disposition.LEAVE_UNREAD
    if request is not None and request.link:
        return Disposition.OPEN_LINK
    return Disposition.MARK_PROCESSED


def processed_label_changes(label_id: Optional[str]) -> dict[str, list[str]]:
    """Gmail `messages.modify` body for a processed email.

    Args:
        label_id: Label to move the email to, or None to only mark it read

    Returns:
        With a label: add it and remove UNREAD and INBOX (a move).
        Without: remove UNREAD only, so the email doesn't vanish from view.
    """
    if label_id:
        return {"addLabelIds": [label_id], "removeLabelIds": [UNREAD, INBOX]}
    return {"removeLabelIds": [UNREAD]}


def build_search_query(sender_emails: list[str], processed_label: Optional[str]) -> str:
    """Gmail search query for unprocessed emails from the authorized senders.

    Args:
        sender_emails: Authorized sender addresses (at least one)
        processed_label: Label of processed emails to exclude, or None

    Returns:
        Gmail search query string
    """
    if len(sender_emails) == 1:
        query = f"from:{sender_emails[0]}"
    else:
        query = "(" + " OR ".join(f"from:{sender}" for sender in sender_emails) + ")"

    # Processed emails are marked read, so unread ones are still to do
    query += " is:unread"

    if processed_label:
        label = f'"{processed_label}"' if " " in processed_label else processed_label
        query += f" -label:{label}"

    return query
