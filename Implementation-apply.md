# Implementation Guide: Adapting fb-monitor to Other Facebook Group Use Cases

## Summary

This project is a local Facebook group monitoring tool built around persistent browser profiles, visible-post extraction, rule-based classification, SQLite storage, Telegram notifications, and a FastAPI dashboard.

It currently targets condo rental posts, but the architecture can be reused for other group-search problems such as finding used goods, job posts, services, collectibles, wholesale items, event tickets, or local marketplace posts.

The next implementer should treat the existing Facebook/session/dashboard code as reusable infrastructure. Most adaptation work should happen in the classifier, config, notification text, dashboard labels, and query defaults.

## Current Architecture

Core flow:

1. User creates Facebook accounts and groups in the dashboard.
2. User opens a persistent Chromium profile per account and logs in manually.
3. The monitor opens a configured Facebook group using that saved profile.
4. It loads the group page, applies recent-activity URL sorting when possible, scrolls a configured number of times, expands visible post text, and extracts visible posts.
5. Each post is classified by rule-based logic.
6. New posts are stored in SQLite.
7. Matching posts trigger Telegram notifications.
8. Dashboard pages show control, posts, group/account management, logs, and SQL query tooling.

Important files:

- `app/facebook/group_reader.py`: Facebook page reading, visible post extraction, post processing.
- `app/monitor.py`: timed session runner, progress, start/finish Telegram summaries.
- `app/classifier/rule_parser.py`: current condo rent/sell classification rules.
- `app/classifier/normalizer.py`: text normalization before regex extraction.
- `app/storage/sqlite_store.py`: SQLite schema and inserts.
- `app/notify/telegram.py`: Telegram post and system message formatting.
- `app/dashboard/server.py`: dashboard UI, APIs, account/group management, query page.
- `config.yaml`: runtime, classifier, accounts, groups, Telegram, notification toggles.

## What To Change For A New Domain

### 1. Define The New Target

Before editing code, write the target in concrete terms:

- What is a match?
- What is definitely not a match?
- What fields should be extracted?
- Which fields are required before a post can be useful?
- What should be shown in Telegram first?
- What should be shown on the Posts page?

Example for used electronics:

- Match: iPhone 15 Pro Max, price <= 28000 THB, battery health >= 85%, unlocked.
- Not match: repair service, accessories only, sold posts, trade-only posts.
- Extract: product model, storage, price, battery health, condition, location.

Example for job posts:

- Match: remote Python job, salary >= configured threshold, full-time.
- Not match: training course, recruiter spam, internship if not wanted.
- Extract: role, salary, location, remote/hybrid/on-site, company, contact.

### 2. Replace Domain Classifier Rules

Main file:

```text
app/classifier/rule_parser.py
```

Current function:

```python
classify_rental_post(...)
```

Recommended approach:

- Keep the public function name initially to minimize refactor blast radius, or rename only if updating all imports.
- Replace condo-specific extraction with new domain extraction.
- Keep return shape compatible where possible:
  - `matched`
  - `status`
  - `confidence`
  - `normalized_text`
  - evidence fields
  - extracted values
  - category

Current domain fields:

- `listing_category`
- `area_sqm`
- `rent_thb`
- `area_ok`
- `rent_ok`
- `area_evidence`
- `rent_evidence`

For a new domain, either:

- Reuse generic columns with renamed UI labels only for a quick adaptation, or
- Add proper columns in `sqlite_store.py` for long-term clarity.

If adding new columns:

- Add them to `POST_COLUMNS`.
- Add them to `CREATE TABLE`.
- Add `_ensure_column(...)` migrations for existing DBs.
- Add them to `build_post_record(...)` in `group_reader.py`.
- Add them to `_fetch_posts(...)` and `_render_post_row(...)` in `dashboard/server.py`.

### 3. Update Text Normalization

Main file:

```text
app/classifier/normalizer.py
```

Use this for domain-independent cleanup:

- Unicode normalization.
- HTML unescape.
- Thai digits to Arabic digits.
- Remove zero-width chars.
- Convert shorthand numbers, such as `12k` to `12000`.
- Normalize units and synonyms.

Add replacements for the new domain.

Examples:

- Phones: `gb`, `กิก`, `tb`, `แบต`, `battery`, `%`.
- Jobs: `k/month`, `ต่อเดือน`, `remote`, `hybrid`, `onsite`.
- Cars: `km`, `กม`, `ปี`, `ไมล์`, `cc`.

Avoid putting too much classification logic in the normalizer. Normalizer should standardize text; classifier should decide meaning.

### 4. Update Config

Main file:

```text
config.yaml
```

Current classifier config is condo-specific:

```yaml
classifier:
  min_area_sqm: 28.0
  max_rent_thb: 11000
  area_operator: ">"
  rent_operator: <=
```

For another domain, replace this with domain-specific thresholds.

Example for used goods:

```yaml
classifier:
  target_keywords:
    - iphone 15 pro max
    - iphone15promax
  max_price_thb: 28000
  min_battery_health: 85
  required_terms:
    - unlock
  excluded_terms:
    - repair
    - case
    - accessories
```

After changing config shape:

- Update `app/config.py` validation.
- Update dashboard settings form in `app/dashboard/server.py`.
- Update classifier calls in `fake_runner.py` and `group_reader.py`.

### 5. Update Storage And Dashboard Columns

Main files:

```text
app/storage/sqlite_store.py
app/dashboard/server.py
```

For a new domain, decide whether the Posts page should show:

- Status
- Category
- Main extracted value, such as price
- Secondary extracted value, such as model, salary, battery, location
- Confidence
- Post text
- Open link
- Obtained/processed time
- Delete

Keep the existing useful UI behavior:

- Search.
- Sort columns.
- Expand post text.
- Open link column.
- Delete record.
- Query page with copy JSON/CSV.

The current rent/area filter should be replaced with the new domain filters.

Example:

- Price max.
- Keyword contains.
- Battery health min.
- Location contains.
- Status/category dropdown.

### 6. Update Telegram Notification Format

Main file:

```text
app/notify/telegram.py
```

Current notification is optimized for condo rent:

- Price score.
- Area score.
- Area/rent/confidence/status.

Replace line 1-2 eye-catcher with domain-specific signals.

Examples:

- Used goods:
  - Line 1: price score.
  - Line 2: condition/battery score.
- Jobs:
  - Line 1: salary score.
  - Line 2: remote/location score.
- Tickets:
  - Line 1: date urgency.
  - Line 2: price score.

Keep these useful fields:

- Notification time.
- Session remaining.
- Obtained at.
- Processed at.
- Status.
- Group.
- Account.
- Text preview.
- Link.

### 7. Update Fake Runner Samples

Main file:

```text
data/sample_posts.txt
```

Replace sample condo posts with representative posts from the new domain.

Include examples for:

- Clear match.
- Clear non-match.
- Missing important value.
- Noise/spam/service post.
- Ambiguous post.
- Realistic long Facebook post.

Then run fake test from the dashboard before touching Facebook group scanning.

### 8. Update Account And Group Setup

Dashboard page:

```text
http://127.0.0.1:8000/groups
```

Use the existing GUI to:

- Add Facebook accounts.
- Open login browser profile per account.
- Add group URLs.
- Copy group entries between accounts.
- Review group coverage across accounts.

Operational rules:

- Only use accounts that are members of the target groups.
- Do not run login and monitor on the same account/profile at the same time.
- Start with one account and one group.
- Use one-time scan first.
- Only start monitor after classifier output looks correct.

Do not add stealth, fingerprint bypass, CAPTCHA handling, proxy rotation, or checkpoint bypass. Keep automation conservative and user-controlled.

## Recommended Adaptation Sequence

1. Copy the repo.
2. Install dependencies if needed:

```powershell
python -m pip install -r requirements.txt
python -m playwright install chromium
```

3. Start dashboard:

```powershell
python -m uvicorn app.dashboard.server:app --host 127.0.0.1 --port 8000
```

4. Open:

```text
http://127.0.0.1:8000
```

5. Update `data/sample_posts.txt` with new-domain examples.
6. Update classifier and config.
7. Run fake test from Control page.
8. Use Query page to inspect stored data:

```sql
SELECT *
FROM posts
ORDER BY first_seen_at DESC
LIMIT 50;
```

9. Add one Facebook group and one account in Manage.
10. Open login profile from Manage.
11. Run one-time scan.
12. Inspect Posts and Query output.
13. Adjust classifier until false positives and false negatives are acceptable.
14. Start short monitor session, such as 1-5 minutes.
15. Only then scale to more groups/accounts.

## Acceptance Checklist

Before considering the adaptation complete:

- `python -m compileall app` passes.
- Fake test produces expected match/non-match statuses.
- One-time scan stores visible posts without crashing.
- Posts page shows the new domain fields clearly.
- Query page can inspect raw and normalized text.
- Telegram notification explains why a post matched.
- Start/finish monitor session notifications still work.
- Sale/spam/noise posts are categorized or excluded as intended.
- Running monitor does not require command-line work.
- A non-technical user can add account, login, add group, scan, and monitor from the GUI.

## Notes For Future Agents

- Preserve the persistent profile model. It is the core safety and usability feature.
- Keep Facebook interaction simple: open group, sort recent activity when possible, scroll, expand visible text, extract visible posts.
- Avoid deep refactors unless needed for the new domain.
- Prefer small classifier changes with sample posts and query inspection.
- If changing DB schema, always add migration via `_ensure_column(...)`.
- If adding a dashboard control, also update the backend endpoint and config validation.
- If adding notification fields, test both matched and non-matched forced notification mode.
- Keep logs detailed. This system is expected to need frequent debugging.

