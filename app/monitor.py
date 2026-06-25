from __future__ import annotations

import argparse
import random
import signal
import time
import traceback
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from app.config import load_config
from app.facebook.group_reader import (
    detect_blocked_state,
    extract_visible_posts,
    process_observed_posts,
    recent_activity_group_url,
    select_account_group,
    wait_then_scroll,
)
from app.storage.sqlite_store import SQLiteStore
from app.notify.telegram import notify_system_message


STOP_REQUESTED = False


def request_stop(_signum: int, _frame: Any) -> None:
    global STOP_REQUESTED
    STOP_REQUESTED = True


def main() -> None:
    try:
        run_monitor()
    except KeyboardInterrupt:
        print("Monitor session interrupted.", flush=True)
    except Exception as exc:
        print("Monitor session crashed.", flush=True)
        print(traceback.format_exc(), flush=True)
        try:
            config = load_config()
            notify_system_message(config, f"Monitor crashed: {exc}\n\n{traceback.format_exc()[-1500:]}")
        except Exception:
            pass


def run_monitor() -> None:
    signal.signal(signal.SIGTERM, request_stop)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, request_stop)

    args = parse_args()
    config = load_config()
    store = SQLiteStore(config["database"]["path"])
    store.initialize()

    account, group = select_account_group(config, args.account, args.group)
    account_name = str(account.get("name") or "").strip()
    group_name = str(group.get("name") or "").strip()
    group_url = str(group.get("url") or "").strip()
    profile_dir = str(account.get("profile_dir") or "").strip()

    if not account_name or not profile_dir or not group_name or not group_url:
        print("Missing account or group configuration in config.yaml.", flush=True)
        return

    if "REPLACE_ME" in group_url:
        print("Group URL still contains REPLACE_ME. Update config.yaml first.", flush=True)
        return

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed in this Python environment.", flush=True)
        print("", flush=True)
        print("Run these commands first:", flush=True)
        print("python -m pip install -r requirements.txt", flush=True)
        print("python -m playwright install chromium", flush=True)
        return

    runtime = config.get("runtime", {})
    headless = bool(runtime.get("headless", False))
    jitter_min = int(runtime.get("jitter_seconds_min", 2))
    jitter_max = int(runtime.get("jitter_seconds_max", 8))
    poll_seconds = int(args.poll_seconds or group.get("poll_seconds") or runtime.get("default_poll_seconds", 20))
    if jitter_max < jitter_min:
        jitter_min, jitter_max = jitter_max, jitter_min

    duration_minutes = max(float(args.duration_minutes), 0.1)
    started_at = datetime.now()
    end_at = started_at + timedelta(minutes=duration_minutes)
    scan_url = recent_activity_group_url(group_url)
    totals = {
        "scan_count": 0,
        "observed_total": 0,
        "inserted_total": 0,
        "duplicate_total": 0,
        "matched_total": 0,
        "notified_total": 0,
    }
    finish_reason = "duration completed"

    print("Monitor session started", flush=True)
    print(f"Account: {account_name}", flush=True)
    print(f"Group: {group_name}", flush=True)
    print(f"URL: {group_url}", flush=True)
    print(f"Best-effort recent activity URL: {scan_url}", flush=True)
    print(f"Duration: {duration_minutes:g} minutes", flush=True)
    print(f"Poll seconds: {poll_seconds}", flush=True)
    print(f"Jitter seconds: {jitter_min}-{jitter_max}", flush=True)
    print(f"Scroll times: {args.scroll_times}", flush=True)
    print(f"Scroll jitter seconds: {args.scroll_jitter_min}-{args.scroll_jitter_max}", flush=True)
    print("Max posts per scan: all visible posts after page load and scroll", flush=True)
    print(f"Notify mode: {args.notify_mode}", flush=True)
    print("", flush=True)
    notify_system_message(
        config,
        build_session_start_message(
            account_name=account_name,
            group_name=group_name,
            group_url=group_url,
            scan_url=scan_url,
            duration_minutes=duration_minutes,
            poll_seconds=poll_seconds,
            jitter_min=jitter_min,
            jitter_max=jitter_max,
            scroll_times=args.scroll_times,
            scroll_jitter_min=args.scroll_jitter_min,
            scroll_jitter_max=args.scroll_jitter_max,
            notify_mode=args.notify_mode,
            started_at=started_at,
        ),
    )

    profile_path = Path(profile_dir)
    profile_path.mkdir(parents=True, exist_ok=True)

    with sync_playwright() as playwright:
        try:
            context = playwright.chromium.launch_persistent_context(
                user_data_dir=str(profile_path),
                headless=headless,
                viewport={"width": 1365, "height": 900},
                locale="th-TH",
            )
        except PlaywrightError as exc:
            print("Could not open the saved browser profile.", flush=True)
            print(str(exc), flush=True)
            print("", flush=True)
            print("If Chromium is missing, run:", flush=True)
            print("python -m playwright install chromium", flush=True)
            return

        try:
            page = context.pages[0] if context.pages else context.new_page()

            while datetime.now() < end_at and not STOP_REQUESTED:
                totals["scan_count"] += 1
                remaining = max(0, int((end_at - datetime.now()).total_seconds()))
                remaining_text = format_seconds(remaining)
                print(f"--- Scan {totals['scan_count']} at {datetime.now().isoformat(timespec='seconds')} ---", flush=True)
                print(f"Remaining session: {remaining_text} ({remaining} seconds)", flush=True)

                try:
                    page.goto(scan_url, wait_until="domcontentloaded", timeout=60000)
                    wait_then_scroll(page, args.scroll_times, args.scroll_jitter_min, args.scroll_jitter_max)

                    blocked_reason = detect_blocked_state(page)
                    if blocked_reason:
                        finish_reason = f"blocked state: {blocked_reason}"
                        message = f"Stopped {account_name}/{group_name}: {blocked_reason}\nSession remaining: {remaining_text}"
                        print(message, flush=True)
                        store.insert_event(
                            machine_name=config["machine"]["name"],
                            account_name=account_name,
                            group_name=group_name,
                            event_type="FACEBOOK_BLOCKED_STATE",
                            message=message,
                        )
                        notify_system_message(config, message)
                        break

                    try:
                        page.wait_for_selector('[role="article"]', timeout=15000)
                    except PlaywrightTimeoutError:
                        finish_reason = "no visible posts found"
                        message = f"No visible Facebook posts were found on the group page.\nSession remaining: {remaining_text}"
                        print(message, flush=True)
                        store.insert_event(
                            machine_name=config["machine"]["name"],
                            account_name=account_name,
                            group_name=group_name,
                            event_type="NO_POSTS_FOUND",
                            message=message,
                        )
                        notify_system_message(config, message)
                        break

                    observed_posts = extract_visible_posts(page, group_url)
                    scan_stats = process_observed_posts(
                        config,
                        store,
                        account,
                        group,
                        observed_posts,
                        notify_mode=args.notify_mode,
                        session_remaining=remaining_text,
                    )
                    totals["observed_total"] += scan_stats["observed"]
                    totals["inserted_total"] += scan_stats["inserted"]
                    totals["duplicate_total"] += scan_stats["duplicates"]
                    totals["matched_total"] += scan_stats["matched"]
                    totals["notified_total"] += scan_stats["notified"]
                except KeyboardInterrupt:
                    finish_reason = "interrupted"
                    print("Monitor session interrupted.", flush=True)
                    break
                except PlaywrightError as exc:
                    finish_reason = f"playwright error: {exc}"
                    message = f"Playwright error while monitoring group: {exc}\nSession remaining: {remaining_text}"
                    print(message, flush=True)
                    store.insert_event(
                        machine_name=config["machine"]["name"],
                        account_name=account_name,
                        group_name=group_name,
                        event_type="PLAYWRIGHT_ERROR",
                        message=message,
                    )
                    notify_system_message(config, message)
                    break

                sleep_seconds = poll_seconds + random.randint(jitter_min, jitter_max)
                sleep_seconds = min(sleep_seconds, max(0, int((end_at - datetime.now()).total_seconds())))
                if sleep_seconds <= 0:
                    break
                print(f"Next scan in {sleep_seconds} seconds.", flush=True)
                print("", flush=True)
                for _ in range(sleep_seconds):
                    if STOP_REQUESTED:
                        finish_reason = "stop requested"
                        break
                    time.sleep(1)
                if STOP_REQUESTED:
                    finish_reason = "stop requested"
                    break
        finally:
            context.close()

    finished_at = datetime.now()
    notify_system_message(
        config,
        build_session_finish_message(
            account_name=account_name,
            group_name=group_name,
            group_url=group_url,
            started_at=started_at,
            finished_at=finished_at,
            finish_reason=finish_reason,
            totals=totals,
        ),
    )
    print("Monitor session finished.", flush=True)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run a timed Facebook group monitor session.")
    parser.add_argument("--account", required=True, help="Account name from config.yaml")
    parser.add_argument("--group", required=True, help="Group name from config.yaml")
    parser.add_argument("--duration-minutes", type=float, default=30, help="Maximum monitor session length")
    parser.add_argument("--poll-seconds", type=int, help="Seconds between group refreshes for this session")
    parser.add_argument("--scroll-times", type=int, default=1, help="Number of page scrolls after each group refresh.")
    parser.add_argument("--scroll-jitter-min", type=int, default=2, help="Minimum seconds to wait around each scroll.")
    parser.add_argument("--scroll-jitter-max", type=int, default=4, help="Maximum seconds to wait around each scroll.")
    parser.add_argument(
        "--notify-mode",
        choices=("matched", "all"),
        default="matched",
        help="Send Telegram only for matched posts or every newly obtained post.",
    )
    return parser.parse_args()


def build_session_start_message(
    *,
    account_name: str,
    group_name: str,
    group_url: str,
    scan_url: str,
    duration_minutes: float,
    poll_seconds: int,
    jitter_min: int,
    jitter_max: int,
    scroll_times: int,
    scroll_jitter_min: int,
    scroll_jitter_max: int,
    notify_mode: str,
    started_at: datetime,
) -> str:
    return "\n".join(
        [
            "FB MONITOR SESSION STARTED",
            f"Account: {account_name}",
            f"Group: {group_name}",
            f"Group URL: {group_url}",
            f"Recent activity URL: {scan_url}",
            f"Duration: {format_seconds(int(duration_minutes * 60))}",
            f"Poll seconds: {poll_seconds}",
            f"Poll jitter: {jitter_min}-{jitter_max} seconds",
            f"Scroll times: {scroll_times}",
            f"Scroll wait: {scroll_jitter_min}-{scroll_jitter_max} seconds",
            f"Notify mode: {notify_mode}",
            f"Started at: {format_datetime(started_at)}",
        ]
    )


def build_session_finish_message(
    *,
    account_name: str,
    group_name: str,
    group_url: str,
    started_at: datetime,
    finished_at: datetime,
    finish_reason: str,
    totals: dict[str, int],
) -> str:
    elapsed_seconds = int((finished_at - started_at).total_seconds())
    return "\n".join(
        [
            "FB MONITOR SESSION FINISHED",
            f"Account: {account_name}",
            f"Group: {group_name}",
            f"Group URL: {group_url}",
            f"Duration: {format_seconds(elapsed_seconds)}",
            f"Finish reason: {finish_reason}",
            "",
            f"Scans: {totals['scan_count']}",
            f"Observed posts: {totals['observed_total']}",
            f"New records: {totals['inserted_total']}",
            f"Duplicates: {totals['duplicate_total']}",
            f"Matched: {totals['matched_total']}",
            f"Telegram post notifications: {totals['notified_total']}",
            "",
            f"Started at: {format_datetime(started_at)}",
            f"Finished at: {format_datetime(finished_at)}",
        ]
    )


def format_seconds(total_seconds: int) -> str:
    seconds = max(0, int(total_seconds))
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def format_datetime(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S")


if __name__ == "__main__":
    main()
