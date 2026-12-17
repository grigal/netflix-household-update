"""Tests for the timing reports written to metrics/ from log events."""

import json

import pytest

from src.timing_report import (
    TimingReportProcessor,
    save_json_timing_data,
    save_verification_timing_report,
)

LINK = "https://www.netflix.com/account/update-primary-location"


@pytest.fixture
def processor(tmp_path):
    return TimingReportProcessor(output_dir=str(tmp_path))


def _feed(processor, *events):
    for event in events:
        assert processor(None, "info", dict(event)) == event  # pass-through


def _reports(tmp_path):
    return [p.read_text() for p in sorted(tmp_path.glob("verification_*.txt"))]


class TestProcessor:
    def test_end_to_end_report(self, processor, tmp_path):
        _feed(
            processor,
            {"event": "email_notification_received", "email_id": "m1", "notification_timestamp": 100.0},
            {"event": "link_extracted_from_email", "email_id": "m1", "link": LINK},
            {"event": "end_to_end_verification_completed", "link": LINK,
             "verification_timestamp": 103.5, "success": True},
        )

        [report] = _reports(tmp_path)
        assert "Result: SUCCESS" in report
        assert "End-to-End Time (Notification → Verification): 3.500s" in report

    def test_no_report_without_timings(self, processor, tmp_path):
        _feed(processor, {"event": "end_to_end_verification_completed", "link": LINK,
                          "verification_timestamp": 1.0, "success": False})
        assert _reports(tmp_path) == []

    @pytest.mark.parametrize(("event", "result"), [("verification_completed", "SUCCESS"),
                                                   ("verification_failed", "FAILED")])
    def test_breakdown_events(self, processor, tmp_path, event, result):
        _feed(
            processor,
            {"event": "verification_timing_breakdown", "url": LINK, "total_seconds": 2.0,
             "page_load_seconds": 1.5},
            {"event": event, "url": LINK},
        )
        [report] = _reports(tmp_path)
        assert f"Result: {result}" in report
        assert "[BOTTLENECK] Page load" in report

    def test_other_events_pass_through(self, processor, tmp_path):
        _feed(processor, {"event": "something_else"}, {"event": "verification_completed", "url": LINK})
        assert _reports(tmp_path) == []


class TestReportFiles:
    @pytest.mark.parametrize(
        ("timings", "expected"),
        [
            ({"total": 2.0, "page_load": 1.5}, "[BOTTLENECK] Page load"),
            ({"total": 2.0, "page_load": 0.2, "login_process": 1.0, "post_login_wait": 0.1},
             "[BOTTLENECK] Login process"),
            ({"total": 2.0, "page_load": 0.2, "click_confirmation": 0.6},
             "[BOTTLENECK] Confirmation button"),
            ({"end_to_end": 4.0, "total": 2.0}, "Browser Verification:  50.0% of end-to-end"),
        ],
    )
    def test_text_report(self, tmp_path, timings, expected):
        path = save_verification_timing_report(True, timings, LINK, output_dir=str(tmp_path))
        assert expected in path.read_text(encoding="utf-8")

    @pytest.mark.parametrize("save", [save_verification_timing_report, save_json_timing_data])
    def test_link_is_shortened(self, tmp_path, save):
        path = save(True, {"total": 1.0}, LINK, output_dir=str(tmp_path))
        text = path.read_text(encoding="utf-8")
        assert LINK not in text
        assert "...y-location" in text

    def test_json_report(self, tmp_path):
        path = save_json_timing_data(False, {"total": 1.0}, "short", output_dir=str(tmp_path))
        data = json.loads(path.read_text())
        assert data["success"] is False
        assert data["link"] == "***"
        assert data["timings"] == {"total": 1.0}

    @pytest.mark.parametrize("save", [save_verification_timing_report, save_json_timing_data])
    def test_unwritable_directory_returns_none(self, tmp_path, save):
        blocker = tmp_path / "file"
        blocker.write_text("")
        assert save(True, {}, LINK, output_dir=str(blocker / "sub")) is None
