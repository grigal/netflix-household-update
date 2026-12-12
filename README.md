# Netflix Household Updater

Confirms Netflix "Update your Netflix Household" requests automatically. It polls
Gmail through the Gmail API for the household email, extracts the verification
link, and clicks the confirmation button in headless Chromium (Playwright).

## How it works

1. Every `GMAIL_POLL_INTERVAL_SECONDS` (default 3 s) it lists unread mail from
   `info@account.netflix.com`.
2. Emails with the subject `Important: How to update your Netflix Household` are
   parsed for the `update-primary-location` / `set-primary` link. The email is
   marked read and labelled `Netflix`; other emails from the sender are marked
   read and skipped.
3. The link is opened in Chromium, Netflix login is done if asked for, and the
   `button[data-uia="set-primary-location-action"]` button is clicked.
4. If the button is missing, a short page summary (title, headings, buttons,
   `data-uia` values, first 600 characters of text) is logged as
   `confirmation_page_summary`, and a screenshot + HTML are saved to `metrics/`.

Links are logged without their query string, so the one-time `nftoken` never
appears in logs.

## Setup

### 1. Google OAuth credentials

1. In [Google Cloud Console](https://console.cloud.google.com/apis/credentials),
   enable the Gmail API and create an **OAuth client ID** of type **Desktop app**.
2. Download it as `creds/credentials.json`.
3. On the OAuth consent screen, set the app to **In production**. In "Testing"
   the refresh token expires after 7 days and the updater stops working.

### 2. Create `token.pickle` (once, on a machine with a browser)

```bash
python -m venv .venv && source .venv/bin/activate
pip install -c constraints.txt -e .
playwright install chromium
NETFLIX_USER=you@example.com NETFLIX_PASS=... python -m src.main
```

A browser window opens for the Google sign-in, and `creds/token.pickle` is
written. Stop the app afterwards.

The pickle is tied to the installed `google-auth` version. If you create it with
different library versions than the image, convert it inside the image instead:
save the credentials with `creds.to_json()` and re-pickle them there with
`Credentials.from_authorized_user_file(...)`.

### 3. Run with Docker

```yaml
services:
  netflix-updater:
    image: ghcr.io/grigal/netflix-updater:latest
    restart: unless-stopped
    environment:
      - NETFLIX_USER=you@example.com
      - NETFLIX_PASS=your_netflix_password
    volumes:
      - ./creds:/app/creds        # credentials.json + token.pickle, writable by uid 1000 (token refresh)
      - ./metrics:/app/metrics    # optional: debug screenshots and timing reports
```

The container cannot do the browser sign-in, so `token.pickle` must exist before
it starts.

## Configuration

| Variable | Default | |
|---|---|---|
| `NETFLIX_USER` | required | Netflix account email |
| `NETFLIX_PASS` | required | Netflix password (used only if Netflix asks to log in) |
| `GMAIL_POLL_INTERVAL_SECONDS` | `3` | 1–60 |
| `MOVE_EMAILS_TO_MAILBOX` | `true` | Label processed emails |
| `MOVE_TO_MAILBOX_NAME` | `Netflix` | Gmail label to apply |
| `SENDER_EMAILS` | `["info@account.netflix.com"]` | JSON list |
| `BUTTON_SEARCH_ATTR_NAME` / `_VALUE` | `data-uia` / `set-primary-location-action` | Confirmation button selector |
| `CREDENTIALS_PATH` / `TOKEN_PATH` | `creds/credentials.json` / `creds/token.pickle` | |
| `LOG_LEVEL` | `INFO` | |
| `GMAIL_DISABLE_SSL_VERIFY` | `false` | Debugging only |

## Images and releases

`.github/workflows/docker.yml` runs the tests, builds the image, smoke-tests it
(`scripts/smoke_test.py`) and pushes to `ghcr.io/grigal/netflix-updater`:

| Event | Tags |
|---|---|
| Push to `main` | `latest`, `sha-<short>` |
| Tag `vX.Y.Z` | `X.Y.Z`, `X.Y` |
| Pull request | Build and test only |

Dependencies are pinned in `constraints.txt` so rebuilds don't change library
versions (which would also break an existing `token.pickle`).

## Development

```bash
pip install -c constraints.txt -e '.[dev]'
pytest
```

See [tests/README.md](tests/README.md).

## Troubleshooting

- **Nothing happens when the email arrives:** only *unread* mail is checked, so
  opening the email first makes the updater skip it. Look for
  `email_filtered_by_subject` if Netflix changed the subject.
- **`confirmation_page_summary` in the logs:** the button wasn't found. The
  summary's `buttons` / `data_uia` show what the page offered; adjust
  `BUTTON_SEARCH_ATTR_VALUE` if Netflix renamed it.
- **`No module named 'google.auth...'` on startup:** `token.pickle` was created
  with a different `google-auth` version; see setup step 2.
- **`invalid_grant`:** the refresh token expired or was revoked. Recreate
  `token.pickle` (and check the consent screen is "In production").

## License

Apache-2.0 – see [LICENSE](LICENSE).
