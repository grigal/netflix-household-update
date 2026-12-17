"""Tests for settings: defaults, validation and environment loading."""

import logging

import pytest
from pydantic import ValidationError
from structlog.testing import capture_logs

from src.config import load_settings
from tests.builders import make_settings


class TestDefaults:
    def test_confirmation_selector_covers_current_and_old_button(self, settings):
        assert settings.confirmation_button_selector == (
            'button[data-uia="update-household-confirm-cta"], '
            'button[data-uia="set-primary-location-action"]'
        )

    def test_confirmation_selector_without_fallbacks(self):
        settings = make_settings(button_search_attr_value="x", button_fallback_attr_values=[])
        assert settings.confirmation_button_selector == 'button[data-uia="x"]'

    def test_slack_is_optional(self, settings):
        assert settings.slack_webhook_url is None

    def test_secrets_are_hidden(self):
        settings = make_settings(slack_webhook_url="https://hooks.slack.test/SECRET")
        assert "SECRET" not in repr(settings)
        assert "pw" not in str(settings.netflix_pass)
        assert settings.get_netflix_password() == "pw"

    def test_logging_level(self):
        assert make_settings(log_level="DEBUG").logging_level == logging.DEBUG


class TestValidation:
    def test_netflix_user_is_stripped(self):
        assert make_settings(netflix_user="  me@example.com ").netflix_user == "me@example.com"

    @pytest.mark.parametrize("user", ["", "   "])
    def test_empty_netflix_user_is_rejected(self, user):
        with pytest.raises(ValidationError):
            make_settings(netflix_user=user)

    def test_sender_emails_are_stripped(self):
        settings = make_settings(sender_emails=[" a@netflix.com ", " "])
        assert settings.sender_emails == ["a@netflix.com"]

    def test_no_sender_is_rejected(self):
        with pytest.raises(ValidationError):
            make_settings(sender_emails=[])

    @pytest.mark.parametrize("interval", [0, 61])
    def test_poll_interval_bounds(self, interval):
        with pytest.raises(ValidationError):
            make_settings(gmail_poll_interval_seconds=interval)


class TestLoadSettings:
    @pytest.fixture(autouse=True)
    def _no_env_file(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)  # an empty directory has no .env

    def test_reads_environment(self, monkeypatch):
        monkeypatch.setenv("NETFLIX_USER", "env@example.com")
        monkeypatch.setenv("NETFLIX_PASS", "pw")
        monkeypatch.setenv("SENDER_EMAILS", '["a@netflix.com", "b@netflix.com"]')
        monkeypatch.setenv("SLACK_WEBHOOK_URL", "https://hooks.slack.test/SECRET")

        with capture_logs() as logs:
            settings = load_settings()

        assert settings.netflix_user == "env@example.com"
        assert settings.sender_emails == ["a@netflix.com", "b@netflix.com"]
        assert logs[0]["slack_configured"] is True
        assert "SECRET" not in str(logs)

    def test_missing_credentials_exit(self, capsys):
        with pytest.raises(SystemExit):
            load_settings()
        assert "NETFLIX_USER" in capsys.readouterr().out
