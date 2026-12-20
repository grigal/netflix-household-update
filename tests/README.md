# Tests

```bash
pip install -c constraints.txt -e '.[dev]'
pytest
```

Every module is tested on its own, with its collaborators replaced by small
fakes, so a change to one step only touches that step's tests. Coverage below
80% fails the run.

| File | Covers |
|------|--------|
| `test_parsers.py` | Email parsing, sender/subject filtering, link extraction, `parse_request` for every kind of email |
| `test_travel_codes.py` | Access code emails (real fixture in `fixtures/`), Slack message format and delivery, spoofing |
| `test_mailbox.py` | The mailbox rules on their own: which emails are fetched, what happens to each email (open link / mark processed / leave unread), which labels change (move out of the inbox, or only mark read) |
| `test_gmail_monitor.py` | That the monitor applies those rules (sends the query and label changes, acts on each disposition), new-message detection, reconnects, labels, polling loop and circuit breaker (Gmail service is a MagicMock) |
| `test_gmail_auth.py` | Loading, refreshing and saving `token.pickle`, first sign-in |
| `test_browser.py` | Login, expired links, returning to the link after login, reading the code (and its fallback), clicking the current/old confirm button, diagnostics, browser pool (on `FakePage`) |
| `test_pipeline.py` | Email queue -> link queue -> browser pool / Slack in `NetflixHouseholdUpdater`, startup and shutdown |
| `test_config.py` | Defaults, validation, loading from environment variables |
| `test_timing_report.py` | Timing reports written to `metrics/` |

Shared helpers, so a change to Settings or the email format is made in one place:

- `builders.py`: `make_settings(**overrides)` and `make_email(subject=, sender=, html=, link=)`
- `fake_page.py`: an in-memory Playwright page; elements are keyed by CSS selector per URL
- `conftest.py`: the `settings` fixture; it also clears the app's environment
  variables so local or CI settings can't change test results

Several tests check that the `nftoken`, the access code and the Slack webhook
URL stay out of the logs.

`scripts/smoke_test.py` runs inside the built Docker image in CI: it imports the
app, launches Chromium, clicks the confirm button (current and old name) and
reads an access code from copies of the real Netflix pages.

```bash
docker run --rm -i <image> python - < scripts/smoke_test.py
```
