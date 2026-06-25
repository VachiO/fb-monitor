from __future__ import annotations

import argparse
import hashlib
import random
import re
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

from app.classifier.rule_parser import classify_rental_post
from app.config import load_config
from app.notify.telegram import notify_post, notify_system_message
from app.storage.sqlite_store import SQLiteStore


LOGIN_OR_CHECKPOINT_TEXT = [
    "log in to facebook",
    "เข้าสู่ระบบ",
    "checkpoint",
    "captcha",
    "security check",
    "confirm your identity",
]

BLOCKED_URL_PARTS = [
    "/login",
    "/checkpoint",
    "captcha",
]

EXPAND_TEXT_LABELS = [
    "See more",
    "\u0e14\u0e39\u0e40\u0e1e\u0e34\u0e48\u0e21\u0e40\u0e15\u0e34\u0e21",
]

POST_LINK_PATTERNS = [
    re.compile(r"/groups/[^/]+/posts/(?P<id>\d+)", re.IGNORECASE),
    re.compile(r"/groups/[^/]+/permalink/(?P<id>\d+)", re.IGNORECASE),
    re.compile(r"/posts/(?P<id>\d+)", re.IGNORECASE),
]


def main() -> None:
    try:
        run_group_reader()
    except Exception as exc:
        print("Facebook group reader crashed.")
        print(traceback.format_exc())
        try:
            config = load_config()
            notify_system_message(config, f"Facebook group reader crashed: {exc}\n\n{traceback.format_exc()[-1500:]}")
        except Exception:
            pass


def run_group_reader() -> None:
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
        print("Missing account or group configuration in config.yaml.")
        return

    if "REPLACE_ME" in group_url:
        print("Group URL still contains REPLACE_ME. Update config.yaml first.")
        return

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeoutError
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed in this Python environment.")
        print("")
        print("Run these commands first:")
        print("python -m pip install -r requirements.txt")
        print("python -m playwright install chromium")
        return

    headless = bool(config.get("runtime", {}).get("headless", False))

    print("Facebook group reader")
    print(f"Account: {account_name}")
    print(f"Group: {group_name}")
    print(f"URL: {group_url}")
    print("Max posts: all visible posts after page load and scroll")
    print(f"Notify mode: {args.notify_mode}")
    print(f"Scroll times: {args.scroll_times}")
    print(f"Scroll jitter seconds: {args.scroll_jitter_min}-{args.scroll_jitter_max}")
    print("")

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
            print("Could not open the saved browser profile.")
            print(str(exc))
            print("")
            print("If Chromium is missing, run:")
            print("python -m playwright install chromium")
            return

        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(recent_activity_group_url(group_url), wait_until="domcontentloaded", timeout=60000)
            wait_then_scroll(page, args.scroll_times, args.scroll_jitter_min, args.scroll_jitter_max)

            blocked_reason = detect_blocked_state(page)
            if blocked_reason:
                message = f"Stopped {account_name}/{group_name}: {blocked_reason}"
                print(message)
                store.insert_event(
                    machine_name=config["machine"]["name"],
                    account_name=account_name,
                    group_name=group_name,
                    event_type="FACEBOOK_BLOCKED_STATE",
                    message=message,
                )
                notify_system_message(config, message)
                return

            try:
                page.wait_for_selector('[role="article"]', timeout=15000)
            except PlaywrightTimeoutError:
                message = "No visible Facebook posts were found on the group page."
                print(message)
                store.insert_event(
                    machine_name=config["machine"]["name"],
                    account_name=account_name,
                    group_name=group_name,
                    event_type="NO_POSTS_FOUND",
                    message=message,
                )
                notify_system_message(config, message)
                return

            observed_posts = extract_visible_posts(page, group_url)
            process_observed_posts(config, store, account, group, observed_posts, notify_mode=args.notify_mode)
        except PlaywrightError as exc:
            message = f"Playwright error while reading group: {exc}"
            print(message)
            store.insert_event(
                machine_name=config["machine"]["name"],
                account_name=account_name,
                group_name=group_name,
                event_type="PLAYWRIGHT_ERROR",
                message=message,
            )
            notify_system_message(config, message)
        finally:
            context.close()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Read visible posts from one configured Facebook group.")
    parser.add_argument("--account", help="Account name from config.yaml")
    parser.add_argument("--group", help="Group name from config.yaml")
    parser.add_argument(
        "--notify-mode",
        choices=("matched", "all"),
        default="matched",
        help="Send Telegram only for matched posts or every newly obtained post.",
    )
    parser.add_argument("--scroll-times", type=int, default=1, help="Number of page scrolls after opening the group.")
    parser.add_argument("--scroll-jitter-min", type=int, default=2, help="Minimum seconds to wait around each scroll.")
    parser.add_argument("--scroll-jitter-max", type=int, default=4, help="Maximum seconds to wait around each scroll.")
    return parser.parse_args()


def select_account_group(
    config: dict[str, Any],
    selected_account: str | None,
    selected_group: str | None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    for account in config.get("accounts", []):
        if not account.get("enabled", True):
            continue
        if selected_account and account.get("name") != selected_account:
            continue

        for group in account.get("groups", []):
            if selected_group and group.get("name") != selected_group:
                continue
            return account, group

    requested = []
    if selected_account:
        requested.append(f"account={selected_account}")
    if selected_group:
        requested.append(f"group={selected_group}")
    suffix = f" ({', '.join(requested)})" if requested else ""
    raise ValueError(f"No enabled account/group found{suffix}.")


def recent_activity_group_url(group_url: str) -> str:
    parsed = urlparse(group_url)
    query = parse_qs(parsed.query)
    query["sorting_setting"] = ["RECENT_ACTIVITY"]
    encoded_query = urlencode(query, doseq=True)
    return urlunparse(parsed._replace(query=encoded_query))


def chronological_group_url(group_url: str) -> str:
    return recent_activity_group_url(group_url)


def wait_then_scroll(page: Any, scroll_times: int = 1, jitter_min: int = 2, jitter_max: int = 4) -> None:
    scroll_count = max(0, int(scroll_times))
    wait_min = max(0, int(jitter_min))
    wait_max = max(0, int(jitter_max))
    if wait_max < wait_min:
        wait_min, wait_max = wait_max, wait_min

    page.wait_for_timeout(random.randint(wait_min, wait_max) * 1000)
    for index in range(scroll_count):
        print(f"Scroll {index + 1}/{scroll_count}", flush=True)
        page.evaluate("window.scrollBy(0, Math.floor(window.innerHeight * 0.85))")
        page.wait_for_timeout(random.randint(wait_min, wait_max) * 1000)


def wait_then_scroll_once(page: Any) -> None:
    wait_then_scroll(page, 1, 2, 4)


def detect_blocked_state(page: Any) -> str | None:
    current_url = page.url.lower()
    for part in BLOCKED_URL_PARTS:
        if part in current_url:
            return f"blocked URL state detected: {page.url}"

    body_text = ""
    try:
        body_text = page.locator("body").inner_text(timeout=3000).lower()
    except Exception:
        return None

    for phrase in LOGIN_OR_CHECKPOINT_TEXT:
        if phrase.lower() in body_text:
            return f"page text indicates login/checkpoint/captcha: {phrase}"

    return None


def extract_visible_posts(page: Any, group_url: str, max_posts: int | None = None) -> list[dict[str, str | None]]:
    articles = page.locator('[role="article"]').all()
    posts: list[dict[str, str | None]] = []
    seen_ids: set[str] = set()
    limit = int(max_posts or 0)

    print(f"Visible article elements: {len(articles)}", flush=True)

    for article in articles:
        if limit > 0 and len(posts) >= limit:
            break

        try:
            expand_article_text(article, page)
            text = clean_post_text(article.inner_text(timeout=3000))
        except Exception:
            continue

        if not is_probable_post_text(text):
            continue

        hrefs = extract_article_links(article, group_url)
        post_id, post_url = identify_post(hrefs, text)

        if post_id in seen_ids:
            continue

        seen_ids.add(post_id)
        posts.append(
            {
                "post_id": post_id,
                "post_url": post_url,
                "post_text": text,
            }
        )

    return posts


def expand_article_text(article: Any, page: Any) -> int:
    try:
        clicked = article.evaluate(
            """
            (article, labels) => {
                let clicked = 0;
                const candidates = Array.from(
                    article.querySelectorAll('div[role="button"], span, a')
                );

                for (const label of labels) {
                    for (const element of candidates) {
                        const text = (element.textContent || '').trim();
                        if (text !== label) {
                            continue;
                        }

                        const rect = element.getBoundingClientRect();
                        if (rect.width === 0 || rect.height === 0) {
                            continue;
                        }

                        element.click();
                        clicked += 1;

                        if (clicked >= 3) {
                            return clicked;
                        }
                    }
                }

                return clicked;
            }
            """,
            EXPAND_TEXT_LABELS,
        )
    except Exception:
        return 0

    if clicked:
        page.wait_for_timeout(500)

    return int(clicked or 0)


def process_observed_posts(
    config: dict[str, Any],
    store: SQLiteStore,
    account: dict[str, Any],
    group: dict[str, Any],
    observed_posts: list[dict[str, str | None]],
    *,
    notify_mode: str = "matched",
    session_remaining: str | None = None,
) -> dict[str, int]:
    classifier_config = config["classifier"]
    machine_name = config["machine"]["name"]
    account_name = str(account["name"])
    group_name = str(group["name"])
    group_url = str(group["url"])

    inserted = 0
    duplicates = 0
    matched = 0
    notified = 0

    for observed_post in observed_posts:
        post_text = str(observed_post.get("post_text") or "")
        result = classify_rental_post(
            post_text,
            min_area_sqm=float(classifier_config["min_area_sqm"]),
            max_rent_thb=int(classifier_config["max_rent_thb"]),
            area_operator=str(classifier_config["area_operator"]),
            rent_operator=str(classifier_config["rent_operator"]),
        )

        post_record = build_post_record(
            machine_name=machine_name,
            account_name=account_name,
            group_name=group_name,
            group_url=group_url,
            observed_post=observed_post,
            result=result,
        )
        post_record["classifier"] = {
            "min_area_sqm": classifier_config["min_area_sqm"],
            "max_rent_thb": classifier_config["max_rent_thb"],
        }
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        post_record["first_seen_at"] = now
        post_record["processed_at"] = now
        if session_remaining:
            post_record["session_remaining"] = session_remaining

        is_new = store.insert_post(post_record)
        if is_new:
            inserted += 1
        else:
            duplicates += 1

        if result["matched"]:
            matched += 1
            print("")
            print("MATCHED")
            print(f"Post ID: {post_record['post_id']}")
            print(f"Area: {result['area_sqm']:g} sqm")
            print(f"Rent: {result['rent_thb']:,} THB/month")
            print(f"Link: {post_record['post_url'] or group_url}")

        should_notify = is_new and (notify_mode == "all" or result["matched"])
        if should_notify and notify_post(config, post_record, result, force=notify_mode == "all"):
            store.update_notified_at(group_url, str(post_record["post_id"]))
            notified += 1

    print("")
    print("Facebook reader summary")
    print(f"Observed posts: {len(observed_posts)}")
    print(f"Inserted: {inserted}")
    print(f"Duplicates: {duplicates}")
    print(f"Matched: {matched}")
    print(f"Notify mode: {notify_mode}")
    if session_remaining:
        print(f"Session remaining: {session_remaining}")
    print(f"Telegram sent: {notified}")
    return {
        "observed": len(observed_posts),
        "inserted": inserted,
        "duplicates": duplicates,
        "matched": matched,
        "notified": notified,
    }


def build_post_record(
    *,
    machine_name: str,
    account_name: str,
    group_name: str,
    group_url: str,
    observed_post: dict[str, str | None],
    result: dict[str, Any],
) -> dict[str, Any]:
    return {
        "machine_name": machine_name,
        "account_name": account_name,
        "group_name": group_name,
        "group_url": group_url,
        "post_id": observed_post["post_id"],
        "post_url": observed_post.get("post_url"),
        "post_text": observed_post["post_text"],
        "normalized_text": result.get("normalized_text"),
        "listing_category": result.get("listing_category", "rent"),
        "area_sqm": result.get("area_sqm"),
        "rent_thb": result.get("rent_thb"),
        "area_ok": result.get("area_ok", False),
        "rent_ok": result.get("rent_ok", False),
        "matched": result.get("matched", False),
        "confidence": result.get("confidence", 0),
        "status": result.get("status", "ERROR"),
        "area_evidence": result.get("area_evidence"),
        "rent_evidence": result.get("rent_evidence"),
        "notified_at": None,
        "raw_json": {
            "source": "facebook_group_reader",
            "classification": result,
            "observed_post": observed_post,
        },
        "classifier": {
            "min_area_sqm": result.get("min_area_sqm"),
            "max_rent_thb": result.get("max_rent_thb"),
        },
    }


def extract_article_links(article: Any, base_url: str) -> list[str]:
    try:
        hrefs = article.locator("a[href]").evaluate_all(
            """
            (links) => links
                .map((link) => link.getAttribute("href"))
                .filter((href) => href && !href.startsWith("#"))
            """
        )
    except Exception:
        return []

    result = []
    for href in hrefs:
        absolute_url = urljoin(base_url, str(href))
        if absolute_url not in result:
            result.append(absolute_url)
    return result


def identify_post(hrefs: list[str], post_text: str) -> tuple[str, str | None]:
    for href in hrefs:
        post_id = extract_post_id_from_url(href)
        if post_id:
            return post_id, href

    fallback = hashlib.sha256(post_text.encode("utf-8")).hexdigest()[:24]
    return f"text:{fallback}", None


def extract_post_id_from_url(url: str) -> str | None:
    parsed = urlparse(url)
    path = parsed.path

    for pattern in POST_LINK_PATTERNS:
        match = pattern.search(path)
        if match:
            return match.group("id")

    query = parse_qs(parsed.query)
    for key in ("story_fbid", "fbid", "multi_permalinks"):
        values = query.get(key)
        if values and values[0].isdigit():
            return values[0]

    return None


def clean_post_text(text: str) -> str:
    lines = []
    ignored_lines = {
        "like",
        "comment",
        "share",
        "send",
        "see more",
        "ดูเพิ่มเติม",
        "ถูกใจ",
        "แสดงความคิดเห็น",
        "แชร์",
    }

    for raw_line in text.splitlines():
        line = " ".join(raw_line.split())
        if not line:
            continue
        if line.lower() in ignored_lines:
            continue
        lines.append(line)

    return "\n".join(lines).strip()


def is_probable_post_text(text: str) -> bool:
    if len(text) < 20:
        return False
    lowered = text.lower()
    if "sponsored" in lowered:
        return False
    return True


if __name__ == "__main__":
    main()
