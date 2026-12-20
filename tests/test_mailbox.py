"""Tests for the mailbox rules: which emails are fetched, what happens to each
email and which Gmail labels change. Pure functions, no Gmail service."""

import pytest

from src.mailbox import (
    INBOX,
    UNREAD,
    Disposition,
    build_search_query,
    decide_disposition,
    processed_label_changes,
)
from src.parsers import NetflixRequest, RequestKind
from tests.builders import HOUSEHOLD_LINK, TRAVEL_LINK

HOUSEHOLD = NetflixRequest(RequestKind.HOUSEHOLD, HOUSEHOLD_LINK)
TRAVEL = NetflixRequest(RequestKind.TRAVEL_CODE, TRAVEL_LINK)
HOUSEHOLD_NO_LINK = NetflixRequest(RequestKind.HOUSEHOLD, None)
TRAVEL_NO_LINK = NetflixRequest(RequestKind.TRAVEL_CODE, None)


class TestDecideDisposition:
    @pytest.mark.parametrize(
        ("request_", "authorized", "expected"),
        [
            (HOUSEHOLD, True, Disposition.OPEN_LINK),
            (TRAVEL, True, Disposition.OPEN_LINK),
            (HOUSEHOLD_NO_LINK, True, Disposition.MARK_PROCESSED),
            (TRAVEL_NO_LINK, True, Disposition.MARK_PROCESSED),
            (None, True, Disposition.MARK_PROCESSED),  # e.g. "Household has been confirmed"
            (None, False, Disposition.LEAVE_UNREAD),
            (HOUSEHOLD, False, Disposition.LEAVE_UNREAD),  # a link never overrides the sender check
        ],
        ids=[
            "household-link",
            "access-code-link",
            "household-without-link",
            "access-code-without-link",
            "other-netflix-email",
            "other-sender",
            "other-sender-with-link",
        ],
    )
    def test_disposition(self, request_, authorized, expected):
        assert decide_disposition(request_, authorized) is expected


class TestProcessedLabelChanges:
    def test_with_label_moves_out_of_inbox(self):
        assert processed_label_changes("Label_1") == {
            "addLabelIds": ["Label_1"],
            "removeLabelIds": [UNREAD, INBOX],
        }

    @pytest.mark.parametrize("label_id", [None, ""])
    def test_without_label_only_marks_read(self, label_id):
        # Removing INBOX without adding a label would hide the email in All Mail
        assert processed_label_changes(label_id) == {"removeLabelIds": [UNREAD]}

    @pytest.mark.parametrize("label_id", ["Label_1", None])
    def test_never_adds_unread_or_inbox_or_removes_other_labels(self, label_id):
        changes = processed_label_changes(label_id)
        assert set(changes.get("removeLabelIds", [])) <= {UNREAD, INBOX}
        assert not {UNREAD, INBOX} & set(changes.get("addLabelIds", []))

    def test_always_marks_read(self):
        for label_id in ("Label_1", None):
            assert UNREAD in processed_label_changes(label_id)["removeLabelIds"]


class TestBuildSearchQuery:
    @pytest.mark.parametrize(
        ("senders", "label", "expected"),
        [
            (["info@account.netflix.com"], "Netflix",
             "from:info@account.netflix.com is:unread -label:Netflix"),
            (["info@account.netflix.com"], None, "from:info@account.netflix.com is:unread"),
            (["a@netflix.com", "b@netflix.com"], None,
             "(from:a@netflix.com OR from:b@netflix.com) is:unread"),
            (["a@netflix.com", "b@netflix.com"], "Netflix",
             "(from:a@netflix.com OR from:b@netflix.com) is:unread -label:Netflix"),
            (["a@netflix.com"], "Netflix Done", 'from:a@netflix.com is:unread -label:"Netflix Done"'),
        ],
        ids=["one-sender", "no-label", "two-senders", "two-senders-label", "label-with-space"],
    )
    def test_query(self, senders, label, expected):
        assert build_search_query(senders, label) == expected
