from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


POST_COLUMNS = [
    "machine_name",
    "account_name",
    "group_name",
    "group_url",
    "post_id",
    "post_url",
    "post_text",
    "normalized_text",
    "listing_category",
    "area_sqm",
    "rent_thb",
    "area_ok",
    "rent_ok",
    "matched",
    "confidence",
    "status",
    "area_evidence",
    "rent_evidence",
    "first_seen_at",
    "processed_at",
    "notified_at",
    "raw_json",
]


class SQLiteStore:
    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)

    def initialize(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS posts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,

                    machine_name TEXT NOT NULL,
                    account_name TEXT NOT NULL,
                    group_name TEXT NOT NULL,
                    group_url TEXT NOT NULL,

                    post_id TEXT NOT NULL,
                    post_url TEXT,
                    post_text TEXT NOT NULL,
                    normalized_text TEXT,
                    listing_category TEXT NOT NULL DEFAULT 'rent',

                    area_sqm REAL,
                    rent_thb INTEGER,

                    area_ok INTEGER NOT NULL DEFAULT 0,
                    rent_ok INTEGER NOT NULL DEFAULT 0,
                    matched INTEGER NOT NULL DEFAULT 0,

                    confidence REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL,

                    area_evidence TEXT,
                    rent_evidence TEXT,

                    first_seen_at TEXT NOT NULL,
                    processed_at TEXT,
                    notified_at TEXT,

                    raw_json TEXT,

                    UNIQUE(group_url, post_id)
                );

                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    machine_name TEXT NOT NULL,
                    account_name TEXT,
                    group_name TEXT,
                    event_type TEXT NOT NULL,
                    message TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            self._ensure_column(connection, "posts", "listing_category", "TEXT NOT NULL DEFAULT 'rent'")

    def insert_post(self, post: dict[str, Any]) -> bool:
        now = utc_now()
        values = {column: post.get(column) for column in POST_COLUMNS}
        values["first_seen_at"] = values["first_seen_at"] or now
        values["processed_at"] = values["processed_at"] or now
        values["confidence"] = float(values["confidence"] or 0)
        values["status"] = values["status"] or "ERROR"
        values["listing_category"] = values["listing_category"] or "rent"

        for key in ("area_ok", "rent_ok", "matched"):
            values[key] = 1 if values.get(key) else 0

        raw_json = values.get("raw_json")
        if raw_json is not None and not isinstance(raw_json, str):
            values["raw_json"] = json.dumps(raw_json, ensure_ascii=False)

        placeholders = ", ".join(f":{column}" for column in POST_COLUMNS)
        columns = ", ".join(POST_COLUMNS)

        with self._connect() as connection:
            cursor = connection.execute(
                f"INSERT OR IGNORE INTO posts ({columns}) VALUES ({placeholders})",
                values,
            )
            return cursor.rowcount == 1

    def get_existing_post_ids(self, group_url: str) -> set[str]:
        with self._connect() as connection:
            rows = connection.execute(
                "SELECT post_id FROM posts WHERE group_url = ?",
                (group_url,),
            ).fetchall()
        return {row["post_id"] for row in rows}

    def update_notified_at(self, group_url: str, post_id: str, notified_at: str | None = None) -> None:
        with self._connect() as connection:
            connection.execute(
                "UPDATE posts SET notified_at = ? WHERE group_url = ? AND post_id = ?",
                (notified_at or utc_now(), group_url, post_id),
            )

    def insert_event(
        self,
        *,
        machine_name: str,
        event_type: str,
        message: str | None = None,
        account_name: str | None = None,
        group_name: str | None = None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO events (
                    machine_name, account_name, group_name, event_type, message, created_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (machine_name, account_name, group_name, event_type, message, utc_now()),
            )

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self.db_path)
        connection.row_factory = sqlite3.Row
        return connection

    @staticmethod
    def _ensure_column(connection: sqlite3.Connection, table: str, column: str, definition: str) -> None:
        columns = [row["name"] for row in connection.execute(f"PRAGMA table_info({table})").fetchall()]
        if column not in columns:
            connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
