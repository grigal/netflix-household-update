"""Configuration management using Pydantic settings."""

import logging
from typing import Literal, Optional

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Gmail API Configuration
    gmail_poll_interval_seconds: int = Field(
        default=3,
        ge=1,
        le=60,
        description="Gmail API polling interval in seconds",
    )
    gmail_disable_ssl_verify: bool = Field(
        default=False,
        description="Disable SSL verification for Gmail API (USE ONLY FOR DEBUGGING SSL ISSUES)",
    )

    # Mailbox Settings
    move_emails_to_mailbox: bool = Field(
        default=True, description="Move processed emails to another folder"
    )
    move_to_mailbox_name: str = Field(
        default="Netflix", description="Destination folder for processed emails"
    )

    # Netflix Credentials
    netflix_user: str = Field(..., description="Netflix account email")
    netflix_pass: SecretStr = Field(..., description="Netflix account password")

    # Application Settings
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="INFO", description="Logging level"
    )

    # Netflix Email Detection Constants
    sender_emails: list[str] = Field(
        default=["info@account.netflix.com"],
        description="Authorized Netflix sender addresses",
    )
    netflix_link_patterns: list[str] = Field(
        default=[
            "www.netflix.com/account/update-primary",
            "www.netflix.com/account/set-primary",
        ],
        description="URL patterns to match in Netflix emails",
    )
    button_search_attr_name: str = Field(
        default="data-uia", description="HTML attribute name for confirmation button"
    )
    button_search_attr_value: str = Field(
        default="update-household-confirm-cta",
        description="HTML attribute value for confirmation button",
    )
    button_fallback_attr_values: list[str] = Field(
        default=["set-primary-location-action"],
        description="Older confirmation button attribute values, tried as well",
    )

    @property
    def confirmation_button_selector(self) -> str:
        """CSS selector matching the confirmation button under any known name."""
        values = [self.button_search_attr_value, *self.button_fallback_attr_values]
        return ", ".join(f'button[{self.button_search_attr_name}="{v}"]' for v in values)

    # Temporary access codes ("Your Netflix temporary access code" emails)
    travel_link_patterns: list[str] = Field(
        default=["www.netflix.com/account/travel/verify"],
        description="URL patterns of the 'Get Code' link in access code emails",
    )
    travel_code_selector: str = Field(
        default='[data-uia="travel-verification-otp"]',
        description="CSS selector of the element showing the access code",
    )
    slack_webhook_url: Optional[SecretStr] = Field(
        default=None,
        description="Slack incoming webhook that receives access codes",
    )

    @field_validator("netflix_user")
    @classmethod
    def validate_not_empty(cls, v: str) -> str:
        """Ensure required string fields are not empty."""
        if not v or not v.strip():
            raise ValueError("Field cannot be empty")
        return v.strip()

    @field_validator("sender_emails")
    @classmethod
    def validate_sender_emails(cls, v: list[str]) -> list[str]:
        """Ensure at least one authorized sender exists."""
        if not v or len(v) == 0:
            raise ValueError("At least one authorized sender email must be configured")
        # Strip whitespace from all sender emails
        return [email.strip() for email in v if email.strip()]

    @property
    def logging_level(self) -> int:
        """Convert log level string to logging constant."""
        return getattr(logging, self.log_level)

    def get_netflix_password(self) -> str:
        """Get Netflix password as plain string."""
        return self.netflix_pass.get_secret_value()


def load_settings() -> Settings:
    """Load and validate settings from environment."""
    try:
        settings = Settings()

        # Log loaded configuration for debugging
        import structlog
        logger = structlog.get_logger(__name__)
        logger.info(
            "configuration_loaded",
            sender_emails=settings.sender_emails,
            netflix_link_patterns=settings.netflix_link_patterns,
            move_emails=settings.move_emails_to_mailbox,
            slack_configured=settings.slack_webhook_url is not None,
        )

        return settings
    except Exception as e:
        print(f"Error loading configuration: {e}")
        print("\nRequired environment variables:")
        print("  - NETFLIX_USER")
        print("  - NETFLIX_PASS")
        print("\nNote: Gmail API authentication uses credentials.json and token.json files")
        print("See .env.example for a template")
        raise SystemExit(1) from e
