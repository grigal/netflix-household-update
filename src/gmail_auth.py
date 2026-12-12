"""Gmail API authentication module using OAuth2."""

import os, sys
import pickle
from pathlib import Path
from typing import Optional

import structlog
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

logger = structlog.get_logger(__name__)

# Gmail API scopes - modify needed to mark emails as read and apply labels
SCOPES = ['https://www.googleapis.com/auth/gmail.modify']

class GmailAuthenticator:
    """Handles Gmail API OAuth2 authentication."""

    def __init__(self, credentials_path: str = None, token_path: str = None):
        """Initialize authenticator with dynamic path discovery.

        Args:
            credentials_path: Path to OAuth2 client credentials JSON file
            token_path: Path to save/load access token pickle file
        """
        # 1. Get the directory where this script resides (src/)
        # 2. Get the parent (the project root)
        project_root = Path(__file__).resolve().parent.parent

        # 3. Set defaults relative to project root
        default_creds = project_root / "creds" / "credentials.json"
        default_token = project_root / "creds" / "token.pickle"

        # 4. Use provided path, Environment Variable, or the smart default
        self.credentials_path = Path(
            credentials_path or os.getenv("CREDENTIALS_PATH", default_creds)
        )
        self.token_path = Path(
            token_path or os.getenv("TOKEN_PATH", default_token)
        )
        
        self._creds: Optional[any] = None # Using any to avoid import requirement here

    def validate_credentials_exist(self) -> None:
        """Validate that required credential files exist.

        Raises:
            FileNotFoundError: If credentials.json not found
            RuntimeError: If running in non-interactive mode without token.pickle
        """
        # Use absolute paths in error messages for easier debugging
        abs_creds = self.credentials_path.absolute()
        abs_token = self.token_path.absolute()

        if not self.credentials_path.exists():
            raise FileNotFoundError(
                f"credentials.json not found at {abs_creds}\n"
                "Download it from Google Cloud Console:\n"
                "https://console.cloud.google.com/apis/credentials\n"
                "1. Go to APIs & Services → Credentials\n"
                "2. Create OAuth 2.0 Client ID (Desktop app)\n"
                "3. Download JSON and save as credentials.json"
            )

        # Check if we're in a non-interactive environment (Docker/headless)
        if not sys.stdin.isatty() and not self.token_path.exists():
            raise RuntimeError(
                f"token.pickle not found at {abs_token}\n"
                "In non-interactive environments (Docker), you must:\n"
                "1. Run authentication locally first: python -m src.main\n"
                "2. Ensure the generated token.pickle is in your 'creds' folder\n"
                f"3. Current directory check: {Path.cwd()}"
            )

    def get_credentials(self) -> Credentials:
        """Get valid Gmail API credentials.

        Returns:
            Valid Google OAuth2 credentials

        Raises:
            FileNotFoundError: If credentials.json not found
            RuntimeError: If in non-interactive mode without token
            Exception: If authentication fails
        """
        # Validate files exist
        self.validate_credentials_exist()

        # Load existing token if available
        if self.token_path.exists():
            logger.debug("loading_existing_token", path=str(self.token_path))
            with open(self.token_path, 'rb') as token:
                self._creds = pickle.load(token)

        # If no valid credentials, authenticate
        if not self._creds or not self._creds.valid:
            if self._creds and self._creds.expired and self._creds.refresh_token:
                logger.info("refreshing_expired_token")
                self._creds.refresh(Request())
            else:
                # First-time authentication requires browser
                logger.info("starting_oauth2_flow")
                logger.info("browser_window_will_open_for_authentication")

                flow = InstalledAppFlow.from_client_secrets_file(
                    str(self.credentials_path),
                    SCOPES
                )
                # Run local server for OAuth callback
                self._creds = flow.run_local_server(port=0)

                logger.info("authentication_successful")

            # Save the credentials for future use
            logger.debug("saving_token", path=str(self.token_path))
            with open(self.token_path, 'wb') as token:
                pickle.dump(self._creds, token)

        return self._creds

    def revoke_credentials(self) -> None:
        """Revoke and delete stored credentials.

        Useful for testing or switching accounts.
        """
        if self.token_path.exists():
            logger.info("deleting_token", path=str(self.token_path))
            os.remove(self.token_path)
            self._creds = None
