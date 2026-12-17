"""Builders for test inputs.

Tests build their inputs through these helpers, so a change to Settings or to
the email format is made here once instead of in every test.
"""

from src.config import Settings

NETFLIX_SENDER = "Netflix <info@account.netflix.com>"
HOUSEHOLD_SUBJECT = "Important: How to update your Netflix Household"
TRAVEL_SUBJECT = "Your Netflix temporary access code"
HOUSEHOLD_LINK = "https://www.netflix.com/account/update-primary-location?nftoken=SECRET&lkid=X"
TRAVEL_LINK = "https://www.netflix.com/account/travel/verify?nftoken=SECRET&messageGuid=g"


def make_settings(**overrides) -> Settings:
    """Settings with test credentials, never read from the environment or .env."""
    values = {"netflix_user": "user@example.com", "netflix_pass": "pw", **overrides}
    return Settings(_env_file=None, **values)


def make_email(
    subject: str = HOUSEHOLD_SUBJECT,
    sender: str = NETFLIX_SENDER,
    html: str | None = None,
    link: str = HOUSEHOLD_LINK,
    date: str | None = "Thu, 17 Dec 2026 20:26:54 +0000",
) -> bytes:
    """Raw RFC 822 email as the Gmail API returns it.

    Args:
        subject: Subject header
        sender: From header
        html: HTML body; defaults to a page with one link to `link`.
            Pass "" for an email without an HTML part.
        link: Link placed in the default body
        date: Date header, or None to leave it out
    """
    if html is None:
        html = f'<html><body><a href="{link}">Yes, This Was Me</a></body></html>'
    headers = [f"From: {sender}", f"Subject: {subject}"]
    if date:
        headers.append(f"Date: {date}")
    if html:
        headers.append("Content-Type: text/html; charset=utf-8")
        body = html
    else:
        headers.append("Content-Type: text/plain; charset=utf-8")
        body = "No HTML here"
    return ("\r\n".join(headers) + "\r\n\r\n" + body).encode()
