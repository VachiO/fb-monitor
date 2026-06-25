# fb-monitor

`fb-monitor` is a Windows-friendly Python project for monitoring posts from user-controlled Facebook browser sessions, classifying posts with simple rules, storing observed posts in SQLite, and sending Telegram notifications for matching posts.

The dashboard includes account/profile login, group management, monitor controls, post review, logs, and read-only SQL query tools.

## Quick Start For A Fresh Clone

Install Python 3.11 or newer, then run:

```powershell
setup_windows.bat
```

Then edit `config.yaml`:

- Add your Facebook account names.
- Add Facebook group URLs.
- Optional: fill `.env` and enable Telegram.

Start the dashboard:

```powershell
run_dashboard.bat
```

Open:

```text
http://127.0.0.1:8000
```

Use `Manage` to open a login browser for each Facebook account, then use `Control` to run one-time scans or monitor sessions.

Do not commit or share:

- `config.yaml`
- `.env`
- `data/monitor.db`
- `profiles/`

## Folder Structure

```text
fb-monitor/
├─ app/
│  ├─ classifier/
│  ├─ notify/
│  ├─ storage/
│  ├─ config.py
│  └─ fake_runner.py
├─ data/
│  └─ sample_posts.txt
├─ profiles/
├─ config.yaml
├─ .env.example
├─ .gitignore
├─ requirements.txt
├─ run_fake_runner.bat
└─ README.md
```

`data/monitor.db` is created automatically when the fake runner starts.

## Setup

Install Python 3.11 or newer, then install dependencies:

```powershell
python -m pip install -r requirements.txt
```

Copy `.env.example` to `.env` if you want to configure Telegram later. Do not put secrets in `config.yaml`.

## Run Fake Runner

```powershell
python -m app.fake_runner
```

Or double-click:

```text
run_fake_runner.bat
```

The fake runner reads `data/sample_posts.txt`, classifies each line as one post, inserts new posts into SQLite, prints matched posts, and skips Telegram while `telegram.enabled` is `false`.

## Run Dashboard

```powershell
python -m uvicorn app.dashboard.server:app --host 127.0.0.1 --port 8000
```

Then open:

```text
http://127.0.0.1:8000
```

The dashboard opens the control console by default. Use it to adjust match criteria, run the fake test, scan a configured Facebook group once, start a timed monitor session, stop a running process, and watch logs.

Monitor sessions support:

- Session length in minutes.
- Notification mode: only matched posts or every new obtained post.
- Group polling by `poll_seconds` plus random jitter from `runtime.jitter_seconds_min` and `runtime.jitter_seconds_max`.
- Best-effort latest sorting by opening Facebook group URLs with `sorting_setting=CHRONOLOGICAL`.

The posts page reads `data/monitor.db` and supports filters:

```text
http://127.0.0.1:8000/posts?status=MATCHED
http://127.0.0.1:8000/posts?group_name=group_01
```

## Read One Facebook Group

After logging in with `login_profiles.bat`, run one conservative group scan:

```powershell
python -m app.facebook.group_reader
```

Or double-click:

```text
run_group_reader.bat
```

The reader opens the first enabled account profile, reads only visible posts from the first configured group, stores new posts in SQLite, classifies them, and sends Telegram notifications for new matched posts. It stops and logs an event if it detects login, checkpoint, or CAPTCHA text.

## Telegram

Telegram is disabled by default:

```yaml
telegram:
  enabled: false
```

To enable it later:

1. Put values in `.env`.
2. Set `telegram.enabled: true` in `config.yaml`.
3. Run the fake runner with a matching sample post.

Required `.env` values:

```text
TELEGRAM_BOT_TOKEN=
TELEGRAM_CHAT_ID=
```

## Accounts And Groups

Accounts and group URLs are configured in `config.yaml`:

```yaml
accounts:
  - name: "fb_acc_01"
    enabled: true
    profile_dir: "profiles/fb_acc_01"
    groups:
      - name: "group_01"
        url: "https://www.facebook.com/groups/REPLACE_ME"
```

Each Facebook account will use one persistent browser profile in a later phase. Phase 1 uses the first enabled account and group only as metadata for fake posts.

## Classifier Rules

The default business rule is:

```text
room area > 30 sqm
monthly rent < 12000 THB
```

Change thresholds and operators in `config.yaml`:

```yaml
classifier:
  min_area_sqm: 30
  max_rent_thb: 12000
  area_operator: ">"
  rent_operator: "<"
```

## Docker Note

Docker files may exist for later backend or dashboard use, but Playwright browser automation for Facebook is intentionally not run in Docker initially. The first target is direct Windows execution with normal user-controlled browser profiles.

## Safety Notes

- This project does not use Facebook Graph API for private groups.
- This project must not implement security bypass, CAPTCHA solving, proxy rotation, fingerprint spoofing, or stealth behavior.
- Future Facebook readers should stop an account worker when login, checkpoint, or CAPTCHA pages appear and log the issue.
- Use only accounts that are members of the groups being monitored.

## Next Phases

1. Test Telegram delivery from the fake runner.
2. Add multi-account scheduling after the single-group monitor is stable.

## Optional Git Setup

Git is not initialized automatically. If you want to create the first commit:

```powershell
git init
git add .
git commit -m "initial project skeleton"
```
