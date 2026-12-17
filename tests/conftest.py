"""Fixtures shared by all tests."""

import pytest

from src.config import Settings
from tests.builders import make_settings


@pytest.fixture(autouse=True)
def _isolate_environment(monkeypatch):
    """Keep the developer's or CI's environment variables out of Settings."""
    for name in [*Settings.model_fields, "credentials_path", "token_path"]:
        monkeypatch.delenv(name.upper(), raising=False)


@pytest.fixture
def settings() -> Settings:
    return make_settings()
