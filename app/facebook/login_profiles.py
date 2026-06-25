from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

from app.config import load_config


FACEBOOK_HOME_URL = "https://www.facebook.com/"


def main() -> None:
    args = parse_args()
    config = load_config()
    accounts = [account for account in config.get("accounts", []) if account.get("enabled", True)]
    if args.account:
        accounts = [account for account in accounts if account.get("name") == args.account]

    if not accounts:
        print("No matching enabled accounts found in config.yaml.")
        return

    try:
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed in this Python environment.")
        print("")
        print("Run these commands first:")
        print("python -m pip install -r requirements.txt")
        print("python -m playwright install chromium")
        return

    print("Manual Facebook profile login")
    print("Each enabled account opens one browser profile.")
    print("Log in manually, then close the browser window to continue.")
    print("")

    with sync_playwright() as playwright:
        for account in accounts:
            account_name = str(account.get("name") or "").strip()
            profile_dir = str(account.get("profile_dir") or "").strip()

            if not account_name:
                print("Skipping account with missing name.")
                continue

            if not profile_dir:
                print(f"Skipping {account_name}: profile_dir is missing.")
                continue

            profile_path = Path(profile_dir)
            profile_path.mkdir(parents=True, exist_ok=True)

            print(f"Opening account: {account_name}")
            print(f"Profile directory: {profile_path}")

            try:
                context = playwright.chromium.launch_persistent_context(
                    user_data_dir=str(profile_path),
                    headless=False,
                    viewport={"width": 1365, "height": 900},
                    locale="th-TH",
                )
            except PlaywrightError as exc:
                print(f"Could not open browser for {account_name}.")
                print(str(exc))
                print("")
                print("If Chromium is missing, run:")
                print("python -m playwright install chromium")
                continue

            try:
                page = _get_or_create_page(context)
                page.goto(FACEBOOK_HOME_URL, wait_until="domcontentloaded", timeout=60000)
                _wait_until_browser_closes(context, account_name)
            except PlaywrightError as exc:
                print(f"Browser error for {account_name}: {exc}")
            finally:
                _close_context(context)

            print(f"Finished account: {account_name}")
            print("")

    print("All enabled account profiles have been processed.")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Open manual Facebook login profiles.")
    parser.add_argument("--account", help="Open only this account name from config.yaml")
    return parser.parse_args()


def _get_or_create_page(context: Any) -> Any:
    if context.pages:
        return context.pages[0]
    return context.new_page()


def _wait_until_browser_closes(context: Any, account_name: str) -> None:
    print(f"Log in to Facebook for {account_name}.")
    print("Close the browser window when this profile is ready.")

    page = _get_or_create_page(context)
    page.wait_for_event("close", timeout=0)


def _close_context(context: Any) -> None:
    try:
        context.close()
    except Exception:
        pass


if __name__ == "__main__":
    main()
