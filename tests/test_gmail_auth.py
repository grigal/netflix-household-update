"""Tests for loading, refreshing and saving the Gmail OAuth token."""

import pickle
from unittest.mock import patch

import pytest

from src.gmail_auth import SCOPES, GmailAuthenticator


class FakeCreds:
    """Picklable stand-in for google.oauth2.credentials.Credentials."""

    def __init__(self, valid=True, expired=False, refresh_token="r"):
        self.valid = valid
        self.expired = expired
        self.refresh_token = refresh_token
        self.refreshed = False

    def refresh(self, request):
        self.valid, self.expired, self.refreshed = True, False, True


@pytest.fixture
def paths(tmp_path):
    creds = tmp_path / "credentials.json"
    creds.write_text("{}")
    return creds, tmp_path / "token.pickle"


@pytest.fixture
def auth(paths):
    return GmailAuthenticator(credentials_path=str(paths[0]), token_path=str(paths[1]))


def _save_token(path, creds):
    path.write_bytes(pickle.dumps(creds))


def _interactive(value):
    return patch("src.gmail_auth.sys.stdin.isatty", return_value=value)


class TestPaths:
    def test_environment_variables(self, monkeypatch, tmp_path):
        monkeypatch.setenv("CREDENTIALS_PATH", str(tmp_path / "c.json"))
        monkeypatch.setenv("TOKEN_PATH", str(tmp_path / "t.pickle"))
        auth = GmailAuthenticator()
        assert auth.credentials_path == tmp_path / "c.json"
        assert auth.token_path == tmp_path / "t.pickle"

    def test_defaults_to_creds_folder(self):
        auth = GmailAuthenticator()
        assert auth.credentials_path.parts[-2:] == ("creds", "credentials.json")
        assert auth.token_path.parts[-2:] == ("creds", "token.pickle")


class TestValidate:
    def test_missing_credentials_json(self, paths, auth):
        paths[0].unlink()
        with pytest.raises(FileNotFoundError, match="credentials.json"):
            auth.validate_credentials_exist()

    def test_missing_token_without_terminal(self, auth):
        with _interactive(False), pytest.raises(RuntimeError, match="token.pickle"):
            auth.validate_credentials_exist()

    def test_missing_token_with_terminal_is_allowed(self, auth):
        with _interactive(True):
            auth.validate_credentials_exist()


class TestGetCredentials:
    def test_valid_token_is_used_as_is(self, paths, auth):
        _save_token(paths[1], FakeCreds())
        before = paths[1].read_bytes()

        creds = auth.get_credentials()

        assert creds.valid and not creds.refreshed
        assert paths[1].read_bytes() == before  # not rewritten

    def test_expired_token_is_refreshed_and_saved(self, paths, auth):
        _save_token(paths[1], FakeCreds(valid=False, expired=True))

        creds = auth.get_credentials()

        assert creds.refreshed
        assert pickle.loads(paths[1].read_bytes()).refreshed

    def test_first_run_opens_browser_sign_in(self, paths, auth):
        with _interactive(True), patch("src.gmail_auth.InstalledAppFlow") as flow:
            flow.from_client_secrets_file.return_value.run_local_server.return_value = FakeCreds()
            creds = auth.get_credentials()

        flow.from_client_secrets_file.assert_called_once_with(str(paths[0]), SCOPES)
        assert creds.valid
        assert paths[1].exists()

    def test_token_without_refresh_token_signs_in_again(self, paths, auth):
        _save_token(paths[1], FakeCreds(valid=False, expired=True, refresh_token=None))
        with patch("src.gmail_auth.InstalledAppFlow") as flow:
            flow.from_client_secrets_file.return_value.run_local_server.return_value = FakeCreds()
            assert auth.get_credentials().valid
        flow.from_client_secrets_file.assert_called_once()


def test_revoke_deletes_token(paths, auth):
    _save_token(paths[1], FakeCreds())
    auth.revoke_credentials()
    assert not paths[1].exists()
    auth.revoke_credentials()  # nothing left to delete
