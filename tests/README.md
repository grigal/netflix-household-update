# Tests

```bash
pip install -c constraints.txt -e '.[dev]'
pytest
```

| File | Covers |
|------|--------|
| `test_parsers.py` | Email parsing, sender/subject filtering, link extraction |
| `test_gmail_monitor.py` | Gmail query, new-message detection, mark-as-processed, circuit breaker, token redaction (Gmail service is mocked) |
| `test_pipeline.py` | Email queue -> link queue -> browser pool / Slack in `NetflixHouseholdUpdater` |
| `test_travel_codes.py` | Access code emails (fixture in `fixtures/`), Slack message format and delivery |
| `test_browser_simple.py` | Browser automation contracts (Playwright is mocked) |

`scripts/smoke_test.py` runs inside the built Docker image in CI: it imports the
app, launches Chromium and checks the page summary logged when the confirm
button is missing, and reads an access code from a copy of the travel page.

```bash
docker run --rm -i <image> python - < scripts/smoke_test.py
```
