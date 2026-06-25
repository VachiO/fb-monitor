from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any
from datetime import datetime, timezone

from app.classifier.rule_parser import classify_rental_post
from app.config import get_first_enabled_group, load_config
from app.notify.telegram import notify_post
from app.storage.sqlite_store import SQLiteStore


SAMPLE_POSTS_PATH = Path("data/sample_posts.txt")


def main() -> None:
    config = load_config()
    database_path = config["database"]["path"]
    store = SQLiteStore(database_path)
    store.initialize()

    posts = _load_sample_posts(SAMPLE_POSTS_PATH)
    if not posts:
        print(f"No sample posts found in {SAMPLE_POSTS_PATH}")
        return

    account, group = get_first_enabled_group(config)
    classifier_config = config["classifier"]
    machine_name = config["machine"]["name"]

    total = 0
    inserted = 0
    duplicates = 0
    matched = 0
    notified = 0

    for post_text in posts:
        total += 1
        result = classify_rental_post(
            post_text,
            min_area_sqm=float(classifier_config["min_area_sqm"]),
            max_rent_thb=int(classifier_config["max_rent_thb"]),
            area_operator=str(classifier_config["area_operator"]),
            rent_operator=str(classifier_config["rent_operator"]),
        )

        post = _build_post_record(
            machine_name=machine_name,
            account_name=account["name"],
            group_name=group["name"],
            group_url=group["url"],
            post_text=post_text,
            result=result,
        )
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        post["first_seen_at"] = now
        post["processed_at"] = now
        post["classifier"] = {
            "min_area_sqm": classifier_config["min_area_sqm"],
            "max_rent_thb": classifier_config["max_rent_thb"],
        }

        is_new = store.insert_post(post)
        if is_new:
            inserted += 1
        else:
            duplicates += 1

        if result["matched"]:
            matched += 1
            print("")
            print("MATCHED")
            print(f"Area: {result['area_sqm']:g} sqm")
            print(f"Rent: {result['rent_thb']:,} THB/month")
            print(f"Text: {post_text}")

        if is_new and notify_post(config, post, result):
            store.update_notified_at(post["group_url"], post["post_id"])
            notified += 1

    print("")
    print("Fake runner summary")
    print(f"Total posts: {total}")
    print(f"Inserted: {inserted}")
    print(f"Duplicates: {duplicates}")
    print(f"Matched: {matched}")
    print(f"Telegram sent: {notified}")
    if not config.get("telegram", {}).get("enabled", False):
        print("Telegram skipped: disabled in config.yaml")
    print(f"Database: {database_path}")


def _load_sample_posts(path: Path) -> list[str]:
    if not path.exists():
        return []
    with path.open("r", encoding="utf-8") as file:
        return [line.strip() for line in file if line.strip()]


def _build_post_record(
    *,
    machine_name: str,
    account_name: str,
    group_name: str,
    group_url: str,
    post_text: str,
    result: dict[str, Any],
) -> dict[str, Any]:
    post_id = hashlib.sha256(post_text.encode("utf-8")).hexdigest()[:20]
    return {
        "machine_name": machine_name,
        "account_name": account_name,
        "group_name": group_name,
        "group_url": group_url,
        "post_id": post_id,
        "post_url": None,
        "post_text": post_text,
        "normalized_text": result.get("normalized_text"),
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
        "raw_json": result,
    }


if __name__ == "__main__":
    main()
