from __future__ import annotations

import html
import json
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import yaml
from fastapi import FastAPI, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from app.config import load_config
from app.storage.sqlite_store import SQLiteStore


app = FastAPI(title="fb-monitor dashboard")
CONTROL_LOG_DIR = Path("data/control_logs")
RUNNING_PROCESSES: dict[str, subprocess.Popen[Any]] = {}


@app.get("/", include_in_schema=False)
def index() -> RedirectResponse:
    return RedirectResponse(url="/control")


@app.get("/posts", response_class=HTMLResponse)
def posts(
    status: str | None = Query(default=None),
    group_name: str | None = Query(default=None),
) -> HTMLResponse:
    config = load_config()
    database_path = Path(config["database"]["path"])
    SQLiteStore(database_path).initialize()

    rows = _fetch_posts(database_path, status=status, group_name=group_name)
    status_counts = _fetch_status_counts(database_path)
    groups = _fetch_group_names(database_path)

    return HTMLResponse(
        _render_page(
            rows=rows,
            status_counts=status_counts,
            groups=groups,
            selected_status=status,
            selected_group=group_name,
            database_path=str(database_path),
            classifier=config.get("classifier", {}),
        )
    )


@app.post("/posts/delete")
async def delete_post(request: Request) -> JSONResponse:
    payload = await request.json()
    try:
        post_id = int(payload.get("id"))
    except (TypeError, ValueError):
        return JSONResponse({"ok": False, "message": "Invalid record."}, status_code=400)

    config = load_config()
    database_path = Path(config["database"]["path"])
    with _connect(database_path) as connection:
        cursor = connection.execute("DELETE FROM posts WHERE id = ?", (post_id,))
        connection.commit()

    if cursor.rowcount == 0:
        return JSONResponse({"ok": False, "message": "Record was not found."}, status_code=404)
    return JSONResponse({"ok": True, "message": "Record deleted."})


@app.get("/control", response_class=HTMLResponse)
def control() -> HTMLResponse:
    config = load_config()
    return HTMLResponse(_render_control_page(config))


@app.get("/groups", response_class=HTMLResponse)
def groups() -> HTMLResponse:
    config = load_config()
    return HTMLResponse(_render_groups_page(config))


@app.get("/query", response_class=HTMLResponse)
def query_page() -> HTMLResponse:
    config = load_config()
    database_path = Path(config["database"]["path"])
    SQLiteStore(database_path).initialize()
    return HTMLResponse(_render_query_page(str(database_path)))


@app.post("/query/run")
async def run_query(request: Request) -> JSONResponse:
    payload = await request.json()
    sql = str(payload.get("sql") or "").strip()
    if not sql:
        return JSONResponse({"ok": False, "message": "Enter a query first."}, status_code=400)

    config = load_config()
    database_path = Path(config["database"]["path"])
    try:
        result = _execute_readonly_query(database_path, sql)
    except sqlite3.Error as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)
    except ValueError as exc:
        return JSONResponse({"ok": False, "message": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, **result})


@app.post("/groups/add")
async def add_group(request: Request) -> JSONResponse:
    payload = await request.json()
    account_name = str(payload.get("account_name") or "").strip()
    group_name = str(payload.get("group_name") or "").strip()
    group_value = str(payload.get("group_value") or "").strip()

    if not account_name or not group_name or not group_value:
        return JSONResponse({"ok": False, "message": "Account, group name, and group ID or URL are required."}, status_code=400)

    config = load_config()
    target_account = None
    for account in config.get("accounts", []):
        if account.get("name") == account_name:
            target_account = account
            break
    if target_account is None:
        return JSONResponse({"ok": False, "message": "Selected account was not found."}, status_code=404)

    groups = target_account.setdefault("groups", [])
    if any(group.get("name") == group_name for group in groups):
        return JSONResponse({"ok": False, "message": "This group name already exists for the selected account."}, status_code=400)

    groups.append(
        {
            "name": group_name,
            "url": normalize_group_url(group_value),
            "poll_seconds": int(config.get("runtime", {}).get("default_poll_seconds", 20)),
        }
    )
    _save_config(config)
    return JSONResponse({"ok": True, "message": "Group saved."})


@app.post("/accounts/rename")
async def rename_account(request: Request) -> JSONResponse:
    payload = await request.json()
    old_name = str(payload.get("old_name") or "").strip()
    new_name = str(payload.get("new_name") or "").strip()
    if not old_name or not new_name:
        return JSONResponse({"ok": False, "message": "Current and new account names are required."}, status_code=400)

    config = load_config()
    accounts = config.get("accounts", [])
    if any(account.get("name") == new_name for account in accounts):
        return JSONResponse({"ok": False, "message": "That account name already exists."}, status_code=400)
    account = _find_account(config, old_name)
    if account is None:
        return JSONResponse({"ok": False, "message": "Account was not found."}, status_code=404)

    account["name"] = new_name
    _save_config(config)
    return JSONResponse({"ok": True, "message": "Account renamed."})


@app.post("/accounts/add")
async def add_account(request: Request) -> JSONResponse:
    payload = await request.json()
    account_name = str(payload.get("account_name") or "").strip()
    profile_dir = str(payload.get("profile_dir") or "").strip()
    if not account_name:
        return JSONResponse({"ok": False, "message": "Account name is required."}, status_code=400)

    config = load_config()
    accounts = config.setdefault("accounts", [])
    if any(account.get("name") == account_name for account in accounts):
        return JSONResponse({"ok": False, "message": "That account name already exists."}, status_code=400)

    if not profile_dir:
        profile_dir = f"profiles/{_safe_key_part(account_name)}"
    accounts.append({"name": account_name, "enabled": True, "profile_dir": profile_dir, "groups": []})
    _save_config(config)
    return JSONResponse({"ok": True, "message": "Account added."})


@app.post("/accounts/login")
async def login_account(request: Request) -> JSONResponse:
    payload = await request.json()
    account_name = str(payload.get("account_name") or "").strip()
    if not account_name:
        return JSONResponse({"ok": False, "message": "Account is required."}, status_code=400)

    config = load_config()
    account = _find_account(config, account_name)
    if account is None or not account.get("enabled", True):
        return JSONResponse({"ok": False, "message": "Enabled account was not found."}, status_code=404)

    profile_dir = str(account.get("profile_dir") or "").strip()
    if not profile_dir:
        return JSONResponse({"ok": False, "message": "Profile folder is missing."}, status_code=400)

    running_key = _running_account_job(account_name)
    login_key = _login_key(account_name)
    if running_key and running_key != login_key:
        return JSONResponse(
            {"ok": False, "message": f"Stop running process first: {running_key}", "key": running_key},
            status_code=400,
        )
    if _job_is_running(login_key):
        return JSONResponse({"ok": False, "message": "Login browser is already open.", "key": login_key})

    command = [sys.executable, "-m", "app.facebook.login_profiles", "--account", account_name]
    process = _start_logged_process(login_key, f"Login profile: {account_name}", command)
    return JSONResponse({"ok": True, "message": "Login browser opened. Close it when finished.", "key": login_key, "pid": process.pid})


@app.post("/groups/update")
async def update_group(request: Request) -> JSONResponse:
    payload = await request.json()
    account_name = str(payload.get("account_name") or "").strip()
    old_group_name = str(payload.get("old_group_name") or "").strip()
    new_group_name = str(payload.get("group_name") or "").strip()
    group_value = str(payload.get("group_value") or "").strip()

    if not account_name or not old_group_name or not new_group_name or not group_value:
        return JSONResponse({"ok": False, "message": "Account, group name, and group ID or URL are required."}, status_code=400)

    config = load_config()
    account = _find_account(config, account_name)
    if account is None:
        return JSONResponse({"ok": False, "message": "Account was not found."}, status_code=404)
    group = _find_group(account, old_group_name)
    if group is None:
        return JSONResponse({"ok": False, "message": "Group was not found."}, status_code=404)
    if new_group_name != old_group_name and any(item.get("name") == new_group_name for item in account.get("groups", [])):
        return JSONResponse({"ok": False, "message": "That group name already exists for this account."}, status_code=400)

    group["name"] = new_group_name
    group["url"] = normalize_group_url(group_value)
    group.setdefault("poll_seconds", int(config.get("runtime", {}).get("default_poll_seconds", 20)))
    _save_config(config)
    return JSONResponse({"ok": True, "message": "Group updated."})


@app.post("/groups/delete")
async def delete_group(request: Request) -> JSONResponse:
    payload = await request.json()
    account_name = str(payload.get("account_name") or "").strip()
    group_name = str(payload.get("group_name") or "").strip()
    if not account_name or not group_name:
        return JSONResponse({"ok": False, "message": "Account and group name are required."}, status_code=400)

    config = load_config()
    account = _find_account(config, account_name)
    if account is None:
        return JSONResponse({"ok": False, "message": "Account was not found."}, status_code=404)
    groups = account.get("groups", [])
    next_groups = [group for group in groups if group.get("name") != group_name]
    if len(next_groups) == len(groups):
        return JSONResponse({"ok": False, "message": "Group was not found."}, status_code=404)

    account["groups"] = next_groups
    _save_config(config)
    return JSONResponse({"ok": True, "message": "Group deleted."})


@app.post("/groups/copy-to-account")
async def copy_group_to_account(request: Request) -> JSONResponse:
    payload = await request.json()
    source_account_name = str(payload.get("source_account") or "").strip()
    target_account_name = str(payload.get("target_account") or "").strip()
    group_name = str(payload.get("group_name") or "").strip()
    if not source_account_name or not target_account_name or not group_name:
        return JSONResponse({"ok": False, "message": "Source account, target account, and group are required."}, status_code=400)

    config = load_config()
    source_account = _find_account(config, source_account_name)
    target_account = _find_account(config, target_account_name)
    if source_account is None or target_account is None:
        return JSONResponse({"ok": False, "message": "Account was not found."}, status_code=404)
    source_group = _find_group(source_account, group_name)
    if source_group is None:
        return JSONResponse({"ok": False, "message": "Group was not found."}, status_code=404)

    target_groups = target_account.setdefault("groups", [])
    source_url = normalize_group_url(str(source_group.get("url") or ""))
    if any(normalize_group_url(str(group.get("url") or "")) == source_url for group in target_groups):
        return JSONResponse({"ok": False, "message": "Target account already has this group URL."}, status_code=400)

    copied_group = dict(source_group)
    copied_group["url"] = source_url
    if any(group.get("name") == copied_group.get("name") for group in target_groups):
        copied_group["name"] = f"{copied_group.get('name')}_{_safe_key_part(target_account_name)}"
    target_groups.append(copied_group)
    _save_config(config)
    return JSONResponse({"ok": True, "message": "Group copied to account."})


@app.post("/control/settings")
async def update_settings(request: Request) -> JSONResponse:
    payload = await request.json()
    config = load_config()

    classifier = config.setdefault("classifier", {})
    runtime = config.setdefault("runtime", {})
    jitter_min = int(payload["jitter_seconds_min"])
    jitter_max = int(payload["jitter_seconds_max"])
    if jitter_min < 0 or jitter_max < 0 or jitter_min > 300 or jitter_max > 300:
        return JSONResponse({"ok": False, "message": "Jitter seconds must be 0-300."}, status_code=400)

    classifier["min_area_sqm"] = float(payload["min_area_sqm"])
    classifier["max_rent_thb"] = int(payload["max_rent_thb"])
    classifier["area_operator"] = str(payload["area_operator"])
    classifier["rent_operator"] = str(payload["rent_operator"])
    if "max_posts_per_scan" in payload:
        runtime["max_posts_per_scan"] = int(payload["max_posts_per_scan"])
    runtime["jitter_seconds_min"] = jitter_min
    runtime["jitter_seconds_max"] = jitter_max

    _save_config(config)
    return JSONResponse({"ok": True, "message": "Settings saved."})


@app.post("/control/run")
async def run_job(request: Request) -> JSONResponse:
    payload = await request.json()
    job = str(payload.get("job") or "")
    account_name = str(payload.get("account_name") or "")
    group_name = str(payload.get("group_name") or "")
    raw_duration_minutes = payload.get("duration_minutes")
    duration_minutes = "30" if raw_duration_minutes is None or raw_duration_minutes == "" else str(raw_duration_minutes)
    raw_poll_seconds = payload.get("poll_seconds")
    poll_seconds = "" if raw_poll_seconds is None or raw_poll_seconds == "" else str(raw_poll_seconds)
    raw_scroll_times = payload.get("scroll_times")
    scroll_times = "1" if raw_scroll_times is None or raw_scroll_times == "" else str(raw_scroll_times)
    raw_scroll_jitter_min = payload.get("scroll_jitter_min")
    scroll_jitter_min = "2" if raw_scroll_jitter_min is None or raw_scroll_jitter_min == "" else str(raw_scroll_jitter_min)
    raw_scroll_jitter_max = payload.get("scroll_jitter_max")
    scroll_jitter_max = "4" if raw_scroll_jitter_max is None or raw_scroll_jitter_max == "" else str(raw_scroll_jitter_max)
    notify_mode = str(payload.get("notify_mode") or "matched")
    if notify_mode not in {"matched", "all"}:
        return JSONResponse({"ok": False, "message": "Invalid notification mode."}, status_code=400)
    try:
        duration_value = float(duration_minutes)
    except ValueError:
        return JSONResponse({"ok": False, "message": "Session length must be a number."}, status_code=400)
    if duration_value < 1 or duration_value > 1440:
        return JSONResponse({"ok": False, "message": "Session length must be 1-1440 minutes."}, status_code=400)
    duration_minutes = str(duration_value)
    if poll_seconds:
        try:
            poll_value = int(poll_seconds)
        except ValueError:
            return JSONResponse({"ok": False, "message": "Poll seconds must be a number."}, status_code=400)
        if poll_value < 5 or poll_value > 3600:
            return JSONResponse({"ok": False, "message": "Poll seconds must be 5-3600."}, status_code=400)
        poll_seconds = str(poll_value)
    try:
        scroll_times_value = int(scroll_times)
        scroll_jitter_min_value = int(scroll_jitter_min)
        scroll_jitter_max_value = int(scroll_jitter_max)
    except ValueError:
        return JSONResponse({"ok": False, "message": "Scroll settings must be whole numbers."}, status_code=400)
    if scroll_times_value < 0 or scroll_times_value > 20:
        return JSONResponse({"ok": False, "message": "Scroll times must be 0-20."}, status_code=400)
    if (
        scroll_jitter_min_value < 0
        or scroll_jitter_max_value < 0
        or scroll_jitter_min_value > 300
        or scroll_jitter_max_value > 300
    ):
        return JSONResponse({"ok": False, "message": "Scroll jitter seconds must be 0-300."}, status_code=400)
    if scroll_jitter_max_value < scroll_jitter_min_value:
        scroll_jitter_min_value, scroll_jitter_max_value = scroll_jitter_max_value, scroll_jitter_min_value
    scroll_times = str(scroll_times_value)
    scroll_jitter_min = str(scroll_jitter_min_value)
    scroll_jitter_max = str(scroll_jitter_max_value)

    if job == "fake_runner":
        key = "fake_runner"
        command = [sys.executable, "-m", "app.fake_runner"]
        label = "Fake runner"
    elif job == "group_reader":
        if not account_name or not group_name:
            return JSONResponse({"ok": False, "message": "Select account and group first."}, status_code=400)
        if _job_is_running(_login_key(account_name)):
            return JSONResponse({"ok": False, "message": "Close the login browser for this account first."}, status_code=400)
        key = _job_key("group_reader", account_name, group_name)
        command = [
            sys.executable,
            "-m",
            "app.facebook.group_reader",
            "--account",
            account_name,
            "--group",
            group_name,
            "--notify-mode",
            notify_mode,
            "--scroll-times",
            scroll_times,
            "--scroll-jitter-min",
            scroll_jitter_min,
            "--scroll-jitter-max",
            scroll_jitter_max,
        ]
        label = f"Group reader: {account_name}/{group_name}"
    elif job == "monitor":
        if not account_name or not group_name:
            return JSONResponse({"ok": False, "message": "Select account and group first."}, status_code=400)
        if _job_is_running(_login_key(account_name)):
            return JSONResponse({"ok": False, "message": "Close the login browser for this account first."}, status_code=400)
        key = _job_key("monitor", account_name, group_name)
        command = [
            sys.executable,
            "-m",
            "app.monitor",
            "--account",
            account_name,
            "--group",
            group_name,
            "--duration-minutes",
            duration_minutes,
            "--notify-mode",
            notify_mode,
            "--scroll-times",
            scroll_times,
            "--scroll-jitter-min",
            scroll_jitter_min,
            "--scroll-jitter-max",
            scroll_jitter_max,
        ]
        if poll_seconds:
            command.extend(["--poll-seconds", poll_seconds])
        label = f"Monitor: {account_name}/{group_name}"
    else:
        return JSONResponse({"ok": False, "message": "Unknown job."}, status_code=400)

    process = RUNNING_PROCESSES.get(key)
    if process and process.poll() is None:
        return JSONResponse({"ok": False, "message": f"{label} is already running.", "key": key})

    log_path = _log_path(key)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = log_path.open("a", encoding="utf-8")
    log_file.write(f"\n\n=== {label} started at {_now_text()} ===\n")
    log_file.flush()

    environment = os.environ.copy()
    environment["PYTHONIOENCODING"] = "utf-8"

    try:
        process = subprocess.Popen(
            command,
            cwd=Path.cwd(),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=environment,
            text=True,
        )
    finally:
        log_file.close()
    RUNNING_PROCESSES[key] = process
    _pid_path(key).write_text(str(process.pid), encoding="utf-8")

    return JSONResponse({"ok": True, "message": f"{label} started.", "key": key})


@app.post("/control/stop")
async def stop_job(request: Request) -> JSONResponse:
    payload = await request.json()
    key = str(payload.get("key") or "")
    process = RUNNING_PROCESSES.get(key)

    if process and process.poll() is None:
        process.terminate()
        _append_log(key, f"\n=== Stop requested at {_now_text()} ===\n")
        return JSONResponse({"ok": True, "message": "Stop requested."})

    pid = _read_pid(key)
    if pid is not None and _terminate_pid(pid):
        _append_log(key, f"\n=== Stop requested at {_now_text()} for PID {pid} ===\n")
        return JSONResponse({"ok": True, "message": "Stop requested."})

    if pid is not None:
        _append_log(key, f"\n=== Stop requested at {_now_text()}, but PID {pid} was not running ===\n")

    if not process or process.poll() is not None:
        return JSONResponse({"ok": False, "message": "This process is not running."})


@app.get("/control/logs", response_class=PlainTextResponse)
def control_logs(key: str = Query(default="fake_runner")) -> PlainTextResponse:
    return PlainTextResponse(_tail_log(_log_path(key)))


@app.get("/control/status")
def control_status() -> JSONResponse:
    statuses = {
        key: {
            "running": process.poll() is None,
            "return_code": process.poll(),
            "pid": process.pid,
        }
        for key, process in RUNNING_PROCESSES.items()
    }
    for pid_file in CONTROL_LOG_DIR.glob("*.pid"):
        key = pid_file.stem
        if key in statuses:
            continue
        pid = _read_pid(key)
        statuses[key] = {
            "running": _pid_exists(pid) if pid is not None else False,
            "return_code": None,
            "pid": pid,
        }
    return JSONResponse({"ok": True, "jobs": statuses})


def _fetch_posts(
    database_path: Path,
    *,
    status: str | None,
    group_name: str | None,
) -> list[sqlite3.Row]:
    where: list[str] = []
    params: list[str] = []

    if status:
        where.append("status = ?")
        params.append(status)

    if group_name:
        where.append("group_name = ?")
        params.append(group_name)

    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    query = f"""
        SELECT
            id, machine_name, account_name, group_name, group_url, post_id, post_url,
            post_text, listing_category, area_sqm, rent_thb, area_ok, rent_ok, matched, confidence,
            status, area_evidence, rent_evidence, first_seen_at, processed_at, notified_at
        FROM posts
        {where_sql}
        ORDER BY first_seen_at DESC, id DESC
        LIMIT 300
    """

    with _connect(database_path) as connection:
        return connection.execute(query, params).fetchall()


def _fetch_status_counts(database_path: Path) -> dict[str, int]:
    with _connect(database_path) as connection:
        rows = connection.execute(
            "SELECT status, COUNT(*) AS count FROM posts GROUP BY status ORDER BY status"
        ).fetchall()
    return {str(row["status"]): int(row["count"]) for row in rows}


def _fetch_group_names(database_path: Path) -> list[str]:
    with _connect(database_path) as connection:
        rows = connection.execute(
            "SELECT DISTINCT group_name FROM posts ORDER BY group_name"
        ).fetchall()
    return [str(row["group_name"]) for row in rows if row["group_name"]]


def _connect(database_path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(database_path)
    connection.row_factory = sqlite3.Row
    return connection


def _connect_readonly(database_path: Path) -> sqlite3.Connection:
    uri = database_path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA query_only = ON")
    return connection


def _execute_readonly_query(database_path: Path, sql: str, limit: int = 500) -> dict[str, Any]:
    if not database_path.exists():
        raise ValueError("Database file was not found.")
    if "\x00" in sql:
        raise ValueError("Invalid query.")

    with _connect_readonly(database_path) as connection:
        cursor = connection.execute(sql)
        if cursor.description is None:
            raise ValueError("Only queries that return rows are supported.")

        columns = [str(column[0]) for column in cursor.description]
        rows = cursor.fetchmany(limit + 1)
        truncated = len(rows) > limit
        if truncated:
            rows = rows[:limit]

    return {
        "columns": columns,
        "rows": [_row_to_dict(row, columns) for row in rows],
        "row_count": len(rows),
        "truncated": truncated,
        "limit": limit,
    }


def _row_to_dict(row: sqlite3.Row, columns: list[str]) -> dict[str, Any]:
    data: dict[str, Any] = {}
    for column in columns:
        value = row[column]
        if isinstance(value, bytes):
            data[column] = value.hex()
        else:
            data[column] = value
    return data


def _shared_css() -> str:
    return """
    :root {
      --bg: #f7f7f4;
      --panel: #ffffff;
      --line: #deded7;
      --text: #1f2523;
      --muted: #68716d;
      --accent: #14745f;
      --accent-soft: #dceee9;
      --warn: #9f5b13;
      --bad: #a13f3f;
      --running: #0f8f5f;
      --running-bg: #cdeee1;
      --running: #0f8f5f;
      --running-bg: #cdeee1;
      --idle-bg: #efefea;
      --mono: Consolas, "Courier New", monospace;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: Arial, Helvetica, sans-serif;
      font-size: 14px;
      line-height: 1.45;
    }
    header {
      border-bottom: 1px solid var(--line);
      background: var(--panel);
      padding: 20px 28px 16px;
    }
    main { padding: 20px 28px 32px; }
    h1 { margin: 0 0 6px; font-size: 24px; letter-spacing: 0; }
    h2 { margin: 0 0 12px; font-size: 16px; letter-spacing: 0; }
    .meta { color: var(--muted); display: flex; flex-wrap: wrap; gap: 12px; }
    .topnav { display: flex; gap: 10px; margin-top: 14px; }
    .topnav a {
      border: 1px solid var(--line);
      border-radius: 6px;
      color: var(--text);
      padding: 7px 10px;
      text-decoration: none;
    }
    .topnav a.active {
      background: var(--accent-soft);
      border-color: var(--accent);
      color: var(--accent);
      font-weight: 700;
    }
    .process-strip {
      align-items: center;
      border: 2px solid transparent;
      border-radius: 8px;
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      justify-content: space-between;
      margin-top: 14px;
      padding: 10px 12px;
    }
    .process-strip.idle {
      background: var(--idle-bg);
      color: var(--muted);
    }
    .process-strip.running {
      background: var(--running-bg);
      border-color: var(--running);
      color: #075a3a;
      font-weight: 700;
    }
    .process-strip button { min-height: 30px; padding: 5px 9px; }
    .grid { display: grid; grid-template-columns: minmax(320px, 420px) minmax(420px, 1fr); gap: 22px; align-items: start; }
    section { background: var(--panel); border: 1px solid var(--line); border-radius: 8px; padding: 16px; margin-bottom: 18px; }
    label { display: block; color: var(--muted); font-size: 12px; margin: 0 0 5px; }
    input, select, button {
      min-height: 38px;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: #fff;
      color: var(--text);
      font: inherit;
      padding: 8px 10px;
    }
    input, select { width: 100%; }
    .row { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 10px; }
    .button-row { display: flex; gap: 10px; flex-wrap: wrap; }
    .subsection { border-top: 1px solid var(--line); margin-top: 14px; padding-top: 14px; }
    button { width: auto; background: var(--accent); border-color: var(--accent); color: #fff; cursor: pointer; font-weight: 700; }
    button.secondary { background: #fff; color: var(--text); border-color: var(--line); }
    button.danger { background: var(--bad); border-color: var(--bad); }
    .status-line { min-height: 22px; color: var(--muted); margin-top: 10px; }
    .hint { color: var(--muted); margin: 0 0 12px; }
    table { width: 100%; border-collapse: collapse; background: var(--panel); border: 1px solid var(--line); }
    th, td { border-bottom: 1px solid var(--line); padding: 10px; text-align: left; vertical-align: top; }
    th { color: var(--muted); font-size: 12px; text-transform: uppercase; letter-spacing: .04em; background: #fbfbf8; }
    @media (max-width: 980px) {
      header, main { padding-left: 16px; padding-right: 16px; }
      .grid, .row { grid-template-columns: 1fr; }
    }
    """


def _render_nav(active: str) -> str:
    items = [
        ("control", "Control", "/control"),
        ("posts", "Posts", "/posts"),
        ("groups", "Manage", "/groups"),
        ("query", "Query", "/query"),
    ]
    links = []
    for key, label, href in items:
        class_name = ' class="active"' if key == active else ""
        links.append(f'<a{class_name} href="{href}">{label}</a>')
    return f'<nav class="topnav" aria-label="Dashboard sections">{"".join(links)}</nav>'


def _shared_header_script() -> str:
    return """
    function refreshPage() {
      window.location.reload();
    }

    async function updateProcessStatus() {
      const response = await fetch('/control/status');
      const data = await response.json();
      const running = Object.entries(data.jobs || {}).filter((entry) => entry[1].running);
      const strip = document.getElementById('process_strip');
      const text = document.getElementById('process_status_text');
      if (!strip || !text) return running;
      if (running.length === 0) {
        strip.className = 'process-strip idle';
        text.textContent = 'No process running';
        return running;
      }
      strip.className = 'process-strip running';
      text.textContent = 'Running: ' + running.map((entry) => `${entry[0]} (PID ${entry[1].pid || '-'})`).join(', ');
      return running;
    }
    """


def _render_groups_page(config: dict[str, Any]) -> str:
    accounts = [account for account in config.get("accounts", []) if account.get("enabled", True)]
    account_options = "\n".join(
        f'<option value="{escape(account.get("name", ""))}">{escape(account.get("name", ""))}</option>'
        for account in accounts
    )
    rows = "\n".join(_render_group_row(account, group) for account in accounts for group in account.get("groups", []))
    if not rows:
        rows = '<tr><td colspan="5">No groups configured.</td></tr>'
    coverage_rows = _render_group_coverage_rows(accounts)
    account_profile_rows = _render_account_profile_rows(accounts)

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Group management</title>
  <style>{_shared_css()}</style>
</head>
<body>
  <header>
    <h1>fb-monitor</h1>
    <div class="meta"><span>Group management</span><span>Edit config.yaml from the dashboard</span></div>
    {_render_nav("groups")}
    {_render_process_strip()}
  </header>
  <main>
    <section>
      <h2>Accounts</h2>
      <p class="hint">Rename account labels used in the dashboard and logs.</p>
      <div class="row">
        <div>
          <label for="rename_account_old">Account</label>
          <select id="rename_account_old">{account_options}</select>
        </div>
        <div>
          <label for="rename_account_new">New account name</label>
          <input id="rename_account_new" type="text" placeholder="fb_acc_01">
        </div>
      </div>
      <div class="button-row">
        <button type="button" onclick="renameAccount()">Rename account</button>
      </div>
      <div id="account_status" class="status-line"></div>
    </section>

    <section>
      <h2>Add Account</h2>
      <p class="hint">Create a local browser profile entry for another Facebook account.</p>
      <div class="row">
        <div>
          <label for="new_account_name">Account name</label>
          <input id="new_account_name" type="text" placeholder="fb_acc_02">
        </div>
        <div>
          <label for="new_profile_dir">Profile folder</label>
          <input id="new_profile_dir" type="text" placeholder="profiles/fb_acc_02">
        </div>
      </div>
      <div class="button-row">
        <button type="button" onclick="addAccount()">Add account</button>
      </div>
      <div id="new_account_status" class="status-line"></div>
    </section>

    <section>
      <h2>Account Profiles</h2>
      <p class="hint">Open the saved browser profile for manual Facebook login.</p>
      <table>
        <thead>
          <tr><th>Account</th><th>Profile folder</th><th>Groups</th><th>Login</th></tr>
        </thead>
        <tbody>{account_profile_rows}</tbody>
      </table>
    </section>

    <section>
      <h2>Add Group</h2>
      <div class="row">
        <div>
          <label for="account_name">Account</label>
          <select id="account_name">{account_options}</select>
        </div>
        <div>
          <label for="group_name">Group name</label>
          <input id="group_name" type="text" placeholder="group_03">
        </div>
      </div>
      <div class="row">
        <div>
          <label for="group_value">Group ID or URL</label>
          <input id="group_value" type="text" placeholder="3557143704534567">
        </div>
      </div>
      <div class="button-row">
        <button type="button" onclick="addGroup()">Save group</button>
      </div>
      <div id="group_status" class="status-line"></div>
    </section>

    <section>
      <h2>Configured Groups</h2>
      <table>
        <thead>
          <tr><th>Account</th><th>Group name</th><th>Group ID or URL</th><th>Open</th><th>Actions</th></tr>
        </thead>
        <tbody>{rows}</tbody>
      </table>
    </section>

    <section>
      <h2>Group Coverage</h2>
      <p class="hint">Check which account already has each group and copy missing group entries when needed.</p>
      <table>
        <thead>
          <tr><th>Group</th><th>URL</th><th>Present accounts</th><th>Missing accounts</th><th>Add to account</th></tr>
        </thead>
        <tbody>{coverage_rows}</tbody>
      </table>
    </section>
  </main>
  <script>
    {_shared_header_script()}
    async function postJson(url, payload) {{
      const response = await fetch(url, {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify(payload)
      }});
      return await response.json();
    }}

    async function renameAccount() {{
      const result = await postJson('/accounts/rename', {{
        old_name: document.getElementById('rename_account_old').value,
        new_name: document.getElementById('rename_account_new').value
      }});
      document.getElementById('account_status').textContent = result.message;
      if (result.ok) window.location.reload();
    }}

    async function addGroup() {{
      const result = await postJson('/groups/add', {{
          account_name: document.getElementById('account_name').value,
          group_name: document.getElementById('group_name').value,
          group_value: document.getElementById('group_value').value
      }});
      document.getElementById('group_status').textContent = result.message;
      if (result.ok) window.location.reload();
    }}

    async function addAccount() {{
      const result = await postJson('/accounts/add', {{
        account_name: document.getElementById('new_account_name').value,
        profile_dir: document.getElementById('new_profile_dir').value
      }});
      document.getElementById('new_account_status').textContent = result.message;
      if (result.ok) window.location.reload();
    }}

    async function loginAccount(button) {{
      const row = button.closest('tr');
      const result = await postJson('/accounts/login', {{
        account_name: row.dataset.account
      }});
      row.querySelector('.login-status').textContent = result.message;
      if (result.key) {{
        row.querySelector('.login-status').textContent = `${{result.message}} Log: ${{result.key}}`;
      }}
    }}

    async function updateGroup(button) {{
      const row = button.closest('tr');
      const result = await postJson('/groups/update', {{
        account_name: row.dataset.account,
        old_group_name: row.dataset.group,
        group_name: row.querySelector('[data-field="group_name"]').value,
        group_value: row.querySelector('[data-field="group_url"]').value
      }});
      row.querySelector('.row-status').textContent = result.message;
      if (result.ok) window.location.reload();
    }}

    async function deleteGroup(button) {{
      const row = button.closest('tr');
      if (!confirm('Delete this group?')) return;
      const result = await postJson('/groups/delete', {{
        account_name: row.dataset.account,
        group_name: row.dataset.group
      }});
      row.querySelector('.row-status').textContent = result.message;
      if (result.ok) window.location.reload();
    }}

    async function copyGroupToAccount(button) {{
      const row = button.closest('tr');
      const target = row.querySelector('[data-field="target_account"]').value;
      if (!target) return;
      const result = await postJson('/groups/copy-to-account', {{
        source_account: row.dataset.sourceAccount,
        group_name: row.dataset.group,
        target_account: target
      }});
      row.querySelector('.coverage-status').textContent = result.message;
      if (result.ok) window.location.reload();
    }}
    setInterval(updateProcessStatus, 2500);
    updateProcessStatus();
  </script>
</body>
</html>"""


def _render_query_page(database_path: str) -> str:
    default_query = """SELECT
  id,
  group_name,
  listing_category,
  status,
  area_sqm,
  rent_thb,
  first_seen_at,
  post_url
FROM posts
ORDER BY first_seen_at DESC
LIMIT 50"""
    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Query console</title>
  <style>
    {_shared_css()}
    .query-layout {{
      display: grid;
      grid-template-columns: minmax(360px, 520px) minmax(480px, 1fr);
      gap: 18px;
      align-items: start;
    }}
    textarea {{
      width: 100%;
      min-height: 280px;
      border: 1px solid var(--line);
      border-radius: 6px;
      color: var(--text);
      font: 13px/1.5 var(--mono);
      padding: 12px;
      resize: vertical;
    }}
    .examples {{ display: grid; gap: 8px; }}
    .example-button {{
      width: 100%;
      text-align: left;
      background: #fff;
      color: var(--text);
      border-color: var(--line);
      font-weight: 400;
    }}
    .result-toolbar {{
      align-items: center;
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      justify-content: space-between;
      margin-bottom: 10px;
    }}
    .copy-buttons {{ display: flex; flex-wrap: wrap; gap: 8px; }}
    .table-wrap {{
      max-height: 70vh;
      overflow: auto;
      border: 1px solid var(--line);
      background: var(--panel);
    }}
    .table-wrap table {{
      border: 0;
      min-width: 900px;
    }}
    td {{
      max-width: 360px;
      overflow-wrap: anywhere;
      white-space: pre-wrap;
    }}
    .empty-result {{
      border: 1px solid var(--line);
      background: var(--panel);
      color: var(--muted);
      padding: 30px;
    }}
    @media (max-width: 1100px) {{
      .query-layout {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>
  <header>
    <h1>fb-monitor</h1>
    <div class="meta">
      <span>Query console</span>
      <span>Database: {escape(database_path)}</span>
      <span>Read-only</span>
    </div>
    {_render_nav("query")}
    {_render_process_strip()}
  </header>
  <main>
    <div class="query-layout">
      <section>
        <h2>Query</h2>
        <p class="hint">Run read-only SQLite queries. Results are capped at 500 rows.</p>
        <textarea id="sql_input" spellcheck="false">{escape(default_query)}</textarea>
        <div class="button-row" style="margin-top: 10px;">
          <button type="button" onclick="runQuery()">Run query</button>
          <button class="secondary" type="button" onclick="copySql()">Copy SQL</button>
        </div>
        <div id="query_status" class="status-line"></div>
        <div class="subsection">
          <h2>Saved Queries</h2>
          <div class="examples">
            <button class="example-button" type="button" onclick="setExample('latest')">Latest posts</button>
            <button class="example-button" type="button" onclick="setExample('matched')">Matched posts by time</button>
            <button class="example-button" type="button" onclick="setExample('summary')">Status summary by group</button>
            <button class="example-button" type="button" onclick="setExample('events')">Recent events</button>
          </div>
        </div>
      </section>

      <section>
        <div class="result-toolbar">
          <h2 style="margin: 0;">Results</h2>
          <div class="copy-buttons">
            <button class="secondary" type="button" onclick="copyJson()">Copy JSON</button>
            <button class="secondary" type="button" onclick="copyCsv()">Copy CSV</button>
          </div>
        </div>
        <div id="result_meta" class="hint">No query has been run.</div>
        <div id="result_area" class="empty-result">Run a query to view results.</div>
      </section>
    </div>
  </main>
  <script>
    const examples = {{
      latest: `{default_query}`,
      matched: `SELECT
  id,
  group_name,
  area_sqm,
  rent_thb,
  confidence,
  first_seen_at,
  post_url
FROM posts
WHERE status = 'MATCHED'
ORDER BY first_seen_at DESC
LIMIT 100`,
      summary: `SELECT
  group_name,
  status,
  COUNT(*) AS total,
  MAX(first_seen_at) AS latest_seen
FROM posts
GROUP BY group_name, status
ORDER BY group_name, status`,
      events: `SELECT
  id,
  account_name,
  group_name,
  event_type,
  message,
  created_at
FROM events
ORDER BY created_at DESC
LIMIT 100`
    }};
    let latestRows = [];
    let latestColumns = [];

    function setExample(key) {{
      document.getElementById('sql_input').value = examples[key] || examples.latest;
    }}

    async function runQuery() {{
      const status = document.getElementById('query_status');
      status.textContent = 'Running query...';
      const response = await fetch('/query/run', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{sql: document.getElementById('sql_input').value}})
      }});
      const result = await response.json();
      if (!result.ok) {{
        status.textContent = result.message || 'Query failed.';
        return;
      }}
      latestRows = result.rows || [];
      latestColumns = result.columns || [];
      status.textContent = 'Query completed.';
      renderResults(result);
    }}

    function renderResults(result) {{
      const meta = document.getElementById('result_meta');
      const area = document.getElementById('result_area');
      const capped = result.truncated ? `, capped at ${{result.limit}} rows` : '';
      meta.textContent = `${{result.row_count}} rows${{capped}}`;
      if (!latestRows.length) {{
        area.className = 'empty-result';
        area.textContent = 'No rows returned.';
        return;
      }}
      const head = latestColumns.map((column) => `<th>${{escapeHtml(column)}}</th>`).join('');
      const body = latestRows.map((row) => {{
        const cells = latestColumns.map((column) => `<td>${{escapeHtml(formatValue(row[column]))}}</td>`).join('');
        return `<tr>${{cells}}</tr>`;
      }}).join('');
      area.className = 'table-wrap';
      area.innerHTML = `<table><thead><tr>${{head}}</tr></thead><tbody>${{body}}</tbody></table>`;
    }}

    function formatValue(value) {{
      if (value === null || value === undefined) return '';
      if (typeof value === 'object') return JSON.stringify(value);
      return String(value);
    }}

    function toCsv() {{
      const lines = [latestColumns.map(csvValue).join(',')];
      for (const row of latestRows) {{
        lines.push(latestColumns.map((column) => csvValue(row[column])).join(','));
      }}
      return lines.join('\\n');
    }}

    function csvValue(value) {{
      const text = formatValue(value);
      return `"${{text.replaceAll('"', '""')}}"`;
    }}

    async function copyJson() {{
      await copyText(JSON.stringify(latestRows, null, 2), 'JSON copied.');
    }}

    async function copyCsv() {{
      await copyText(toCsv(), 'CSV copied.');
    }}

    async function copySql() {{
      await copyText(document.getElementById('sql_input').value, 'SQL copied.');
    }}

    async function copyText(text, message) {{
      if (!text) {{
        document.getElementById('query_status').textContent = 'Nothing to copy.';
        return;
      }}
      await navigator.clipboard.writeText(text);
      document.getElementById('query_status').textContent = message;
    }}

    function escapeHtml(value) {{
      return String(value)
        .replaceAll('&', '&amp;')
        .replaceAll('<', '&lt;')
        .replaceAll('>', '&gt;')
        .replaceAll('"', '&quot;')
        .replaceAll("'", '&#039;');
    }}

    {_shared_header_script()}
    setInterval(updateProcessStatus, 2500);
    updateProcessStatus();
  </script>
</body>
</html>"""


def _render_group_row(account: dict[str, Any], group: dict[str, Any]) -> str:
    url = str(group.get("url") or "")
    account_name = str(account.get("name") or "")
    group_name = str(group.get("name") or "")
    return f"""
      <tr data-account="{escape(account_name)}" data-group="{escape(group_name)}">
        <td>{escape(account_name)}</td>
        <td><input data-field="group_name" type="text" value="{escape(group_name)}"></td>
        <td><input data-field="group_url" type="text" value="{escape(url)}"></td>
        <td><a href="{escape(url)}" target="_blank" rel="noreferrer">Open</a></td>
        <td>
          <div class="button-row">
            <button type="button" onclick="updateGroup(this)">Save</button>
            <button class="danger" type="button" onclick="deleteGroup(this)">Delete</button>
          </div>
          <div class="row-status status-line"></div>
        </td>
      </tr>"""


def _render_account_profile_rows(accounts: list[dict[str, Any]]) -> str:
    if not accounts:
        return '<tr><td colspan="4">No accounts configured.</td></tr>'
    rows = []
    for account in accounts:
        account_name = str(account.get("name") or "")
        profile_dir = str(account.get("profile_dir") or "")
        group_count = len(account.get("groups", []))
        rows.append(
            f"""
      <tr data-account="{escape(account_name)}">
        <td>{escape(account_name)}</td>
        <td>{escape(profile_dir)}</td>
        <td>{group_count}</td>
        <td>
          <div class="button-row">
            <button type="button" onclick="loginAccount(this)">Open login</button>
          </div>
          <div class="login-status status-line"></div>
        </td>
      </tr>"""
        )
    return "\n".join(rows)


def _render_group_coverage_rows(accounts: list[dict[str, Any]]) -> str:
    if not accounts:
        return '<tr><td colspan="5">No accounts configured.</td></tr>'

    account_names = [str(account.get("name") or "") for account in accounts if account.get("name")]
    grouped: dict[str, dict[str, Any]] = {}
    for account in accounts:
        account_name = str(account.get("name") or "")
        for group in account.get("groups", []):
            url = normalize_group_url(str(group.get("url") or ""))
            if not url:
                continue
            item = grouped.setdefault(
                url,
                {
                    "name": str(group.get("name") or url),
                    "url": url,
                    "source_account": account_name,
                    "accounts": [],
                },
            )
            item["accounts"].append(account_name)

    if not grouped:
        return '<tr><td colspan="5">No groups configured.</td></tr>'

    rows = []
    for item in sorted(grouped.values(), key=lambda value: str(value["name"]).lower()):
        present = sorted(set(item["accounts"]))
        missing = [name for name in account_names if name not in present]
        if missing:
            options = '<option value="">Select account</option>' + "".join(
                f'<option value="{escape(name)}">{escape(name)}</option>' for name in missing
            )
            action = (
                f'<select data-field="target_account">{options}</select>'
                '<div class="button-row" style="margin-top: 8px;">'
                '<button type="button" onclick="copyGroupToAccount(this)">Add</button>'
                '</div><div class="coverage-status status-line"></div>'
            )
        else:
            action = '<span class="meta">Complete</span>'
        rows.append(
            f"""
      <tr data-source-account="{escape(item['source_account'])}" data-group="{escape(item['name'])}">
        <td>{escape(item['name'])}</td>
        <td><a href="{escape(item['url'])}" target="_blank" rel="noreferrer">Open</a></td>
        <td>{escape(', '.join(present))}</td>
        <td>{escape(', '.join(missing) if missing else '-')}</td>
        <td>{action}</td>
      </tr>"""
        )
    return "\n".join(rows)


def normalize_group_url(value: str) -> str:
    cleaned = value.strip()
    if re.fullmatch(r"\d+", cleaned):
        return f"https://www.facebook.com/groups/{cleaned}"
    cleaned = cleaned.rstrip("/")
    match = re.search(r"facebook\.com/groups/([^/?#]+)", cleaned)
    if match:
        return f"https://www.facebook.com/groups/{match.group(1)}"
    return cleaned


def _find_account(config: dict[str, Any], account_name: str) -> dict[str, Any] | None:
    for account in config.get("accounts", []):
        if account.get("name") == account_name:
            return account
    return None


def _find_group(account: dict[str, Any], group_name: str) -> dict[str, Any] | None:
    for group in account.get("groups", []):
        if group.get("name") == group_name:
            return group
    return None


def _render_control_page(config: dict[str, Any]) -> str:
    classifier = config.get("classifier", {})
    runtime = config.get("runtime", {})
    accounts = [account for account in config.get("accounts", []) if account.get("enabled", True)]
    selected_account = str(accounts[0].get("name")) if accounts else ""
    selected_group = ""
    if accounts and accounts[0].get("groups"):
        selected_group = str(accounts[0]["groups"][0].get("name"))
    database_path = str(config.get("database", {}).get("path", ""))
    min_area_sqm = classifier.get("min_area_sqm", 30)
    area_operator = str(classifier.get("area_operator", ">"))
    max_rent_thb = classifier.get("max_rent_thb", 12000)
    rent_operator = str(classifier.get("rent_operator", "<"))
    default_poll_seconds = runtime.get("default_poll_seconds", 20)
    jitter_seconds_min = runtime.get("jitter_seconds_min", 2)
    jitter_seconds_max = runtime.get("jitter_seconds_max", 8)
    default_scroll_times = runtime.get("default_scroll_times", 1)
    default_scroll_jitter_min = runtime.get("default_scroll_jitter_min", 2)
    default_scroll_jitter_max = runtime.get("default_scroll_jitter_max", 4)
    group_map_json = build_group_map_json(accounts)

    job_options = ["fake_runner"]
    for account in accounts:
        account_name = str(account.get("name") or "")
        for group in account.get("groups", []):
            group_name = str(group.get("name") or "")
            if account_name and group_name:
                job_options.append(_job_key("group_reader", account_name, group_name))
                job_options.append(_job_key("monitor", account_name, group_name))

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>fb-monitor control</title>
  <style>
    :root {{
      --bg: #f7f7f4;
      --panel: #ffffff;
      --line: #deded7;
      --text: #1f2523;
      --muted: #68716d;
      --accent: #14745f;
      --accent-soft: #dceee9;
      --running: #0f8f5f;
      --running-bg: #cdeee1;
      --bad: #a13f3f;
      --mono: Consolas, "Courier New", monospace;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: Arial, Helvetica, sans-serif;
      font-size: 14px;
      line-height: 1.45;
    }}
    header {{
      border-bottom: 1px solid var(--line);
      background: var(--panel);
      padding: 20px 28px 16px;
    }}
    main {{ padding: 20px 28px 32px; }}
    h1 {{ margin: 0 0 6px; font-size: 24px; letter-spacing: 0; }}
    h2 {{ margin: 0 0 12px; font-size: 16px; letter-spacing: 0; }}
    h3 {{ margin: 0 0 10px; font-size: 13px; letter-spacing: 0; }}
    .meta {{ color: var(--muted); display: flex; flex-wrap: wrap; gap: 12px; }}
    .topnav {{ display: flex; gap: 10px; margin-top: 14px; }}
    .topnav a {{
      border: 1px solid var(--line);
      border-radius: 6px;
      color: var(--text);
      padding: 7px 10px;
      text-decoration: none;
    }}
    .topnav a.active {{
      background: var(--accent-soft);
      border-color: var(--accent);
      color: var(--accent);
      font-weight: 700;
    }}
    .process-strip {{
      align-items: center;
      border: 2px solid transparent;
      border-radius: 8px;
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      justify-content: space-between;
      margin-top: 14px;
      padding: 10px 12px;
    }}
    .process-strip.idle {{
      background: #eeeeea;
      color: var(--muted);
    }}
    .process-strip.running {{
      background: var(--running-bg);
      border-color: var(--running);
      color: #075a3a;
      font-weight: 700;
    }}
    .process-strip button {{
      min-height: 30px;
      padding: 5px 9px;
    }}
    .process-strip {{
      align-items: center;
      border: 2px solid transparent;
      border-radius: 6px;
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      justify-content: space-between;
      margin-top: 14px;
      padding: 9px 10px;
    }}
    .process-strip.idle {{
      background: #eeeeea;
      color: var(--muted);
    }}
    .process-strip.running {{
      background: var(--running-bg);
      border-color: var(--running);
      color: #075a3a;
      font-weight: 700;
    }}
    .process-strip button {{
      min-height: 30px;
      padding: 5px 9px;
    }}
    .process-strip {{
      align-items: center;
      border: 2px solid transparent;
      border-radius: 6px;
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      justify-content: space-between;
      margin-top: 14px;
      padding: 9px 10px;
    }}
    .process-strip.idle {{
      background: #eeeeea;
      color: var(--muted);
    }}
    .process-strip.running {{
      background: var(--running-bg);
      border-color: var(--running);
      color: #075a3a;
      font-weight: 700;
    }}
    .process-strip button {{
      min-height: 30px;
      padding: 5px 9px;
    }}
    .control-grid {{
      display: grid;
      grid-template-columns: repeat(3, minmax(260px, 1fr));
      gap: 16px;
      align-items: start;
    }}
    .progress-panel {{
      border-color: var(--accent);
      margin-bottom: 16px;
      padding: 18px;
    }}
    .log-panel {{ margin-top: 16px; }}
    section {{
      background: var(--panel);
      border: 1px solid var(--line);
      border-radius: 8px;
      padding: 16px;
      margin: 0;
    }}
    label {{
      display: block;
      color: var(--muted);
      font-size: 12px;
      margin: 0 0 5px;
    }}
    input, select, button {{
      width: 100%;
      min-height: 38px;
      border: 1px solid var(--line);
      border-radius: 6px;
      background: #fff;
      color: var(--text);
      font: inherit;
      padding: 8px 10px;
    }}
    .row {{ display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 10px; }}
    .button-row {{ display: flex; gap: 10px; flex-wrap: wrap; }}
    .button-row button {{ flex: 0 0 auto; }}
    .subsection {{
      border-top: 1px solid var(--line);
      margin-top: 14px;
      padding-top: 14px;
    }}
    .section-note {{ color: var(--muted); font-size: 12px; margin: -4px 0 12px; }}
    button {{
      width: auto;
      background: var(--accent);
      border-color: var(--accent);
      color: #fff;
      cursor: pointer;
      font-weight: 700;
    }}
    button.secondary {{ background: #fff; color: var(--text); border-color: var(--line); }}
    button.danger {{ background: var(--bad); border-color: var(--bad); }}
    .status-line {{
      min-height: 22px;
      color: var(--muted);
      margin-top: 10px;
    }}
    .log-toolbar {{
      display: flex;
      gap: 10px;
      align-items: center;
      margin-bottom: 10px;
    }}
    .log-toolbar select {{ width: auto; min-width: 260px; }}
    pre {{
      min-height: 520px;
      max-height: 68vh;
      overflow: auto;
      margin: 0;
      padding: 14px;
      background: #101614;
      color: #dfe9e4;
      border-radius: 8px;
      font-family: var(--mono);
      font-size: 12px;
      white-space: pre-wrap;
    }}
    .hint {{ color: var(--muted); margin: 0 0 12px; }}
    .progress-wrap {{
      margin-top: 4px;
    }}
    progress {{
      width: 100%;
      height: 34px;
      accent-color: var(--accent);
    }}
    .countdown {{
      align-items: center;
      color: var(--text);
      display: flex;
      justify-content: space-between;
      margin-top: 10px;
      gap: 10px;
      font-size: 16px;
      font-weight: 700;
    }}
    @media (max-width: 980px) {{
      header, main {{ padding-left: 16px; padding-right: 16px; }}
      .control-grid {{ grid-template-columns: 1fr; }}
      .row {{ grid-template-columns: 1fr; }}
    }}
  </style>
</head>
<body>
  <header>
    <h1>fb-monitor</h1>
    <div class="meta">
      <span>Control console</span>
      <span>Database: {escape(database_path)}</span>
    </div>
    {_render_nav("control")}
    {_render_process_strip()}
  </header>
  <main>
    <section class="progress-panel">
      <h2>Monitor Progress</h2>
      <div class="progress-wrap">
        <progress id="monitor_progress" value="0" max="100"></progress>
        <div class="countdown">
          <span id="monitor_countdown">No active monitor session</span>
          <span id="monitor_progress_label">0%</span>
        </div>
      </div>
    </section>

    <div class="control-grid">
        <section>
          <h2>Match Criteria</h2>
          <p class="hint">Saved defaults for deciding which posts match your target rent and area.</p>
          <div class="row">
            <div>
              <label for="min_area_sqm">Minimum area</label>
              <input id="min_area_sqm" type="number" min="0" step="0.1" value="{escape(min_area_sqm)}">
            </div>
            <div>
              <label for="area_operator">Area operator</label>
              {_render_operator_select("area_operator", area_operator)}
            </div>
          </div>
          <div class="row">
            <div>
              <label for="max_rent_thb">Maximum rent</label>
              <input id="max_rent_thb" type="number" min="0" step="1" value="{escape(max_rent_thb)}">
            </div>
            <div>
              <label for="rent_operator">Rent operator</label>
              {_render_operator_select("rent_operator", rent_operator)}
            </div>
          </div>
          <div class="button-row">
            <button type="button" onclick="saveSettings()">Save settings</button>
          </div>
        </section>

        <section>
          <h2>Scan Defaults</h2>
          <p class="hint">Shared timing used by one-time scans and monitor sessions.</p>
          <div class="row">
            <div>
              <label for="jitter_seconds_min">Minimum poll jitter</label>
              <input id="jitter_seconds_min" type="number" min="0" max="300" step="1" value="{escape(jitter_seconds_min)}">
            </div>
            <div>
              <label for="jitter_seconds_max">Maximum poll jitter</label>
              <input id="jitter_seconds_max" type="number" min="0" max="300" step="1" value="{escape(jitter_seconds_max)}">
            </div>
          </div>
          <div class="button-row">
            <button type="button" onclick="saveSettings()">Save settings</button>
          </div>
          <div id="settings_status" class="status-line"></div>
        </section>

        <section>
          <h2>Fake Test</h2>
          <p class="hint">Runs the sample posts through the current matching settings.</p>
          <div class="button-row">
            <button type="button" onclick="runFakeRunner()">Run fake test</button>
          </div>
          <div id="fake_status" class="status-line"></div>
        </section>

        <section>
          <h2>Target</h2>
          <p class="hint">Selected account and group for one-time scans and monitor sessions.</p>
          <div class="row">
            <div>
              <label for="account_name">Account</label>
              {_render_account_select(accounts, selected_account)}
            </div>
            <div>
              <label for="group_name">Group</label>
              {_render_group_select(accounts, selected_group)}
            </div>
          </div>
        </section>

        <section>
          <h2>One-Time Scan</h2>
          <p class="hint">Open the selected group once, scroll a controlled number of times, then process visible posts.</p>
          <div class="row">
            <div>
              <label for="scan_scroll_times">Scroll times</label>
              <input id="scan_scroll_times" type="number" min="0" max="20" step="1" value="{escape(default_scroll_times)}">
            </div>
            <div>
              <label for="scan_notify_mode">Notification mode</label>
              <select id="scan_notify_mode">
                <option value="matched" selected>Only matched posts</option>
                <option value="all">Every new obtained post</option>
              </select>
            </div>
          </div>
          <div class="row">
            <div>
              <label for="scan_scroll_jitter_min">Minimum scroll wait</label>
              <input id="scan_scroll_jitter_min" type="number" min="0" max="300" step="1" value="{escape(default_scroll_jitter_min)}">
            </div>
            <div>
              <label for="scan_scroll_jitter_max">Maximum scroll wait</label>
              <input id="scan_scroll_jitter_max" type="number" min="0" max="300" step="1" value="{escape(default_scroll_jitter_max)}">
            </div>
          </div>
          <div class="button-row">
            <button type="button" onclick="runGroupReader()">Scan selected group once</button>
          </div>
          <div id="scan_status" class="status-line"></div>
        </section>

        <section>
          <h2>Monitor Session</h2>
          <p class="hint">Start a timed refresh loop for the selected group.</p>
          <div class="subsection">
            <div class="row">
              <div>
                <label for="duration_minutes">Session length</label>
                <input id="duration_minutes" type="number" min="1" max="1440" step="1" value="30">
              </div>
              <div>
                <label for="poll_seconds">Poll seconds</label>
                <input id="poll_seconds" type="number" min="5" max="3600" step="1" value="{escape(default_poll_seconds)}">
              </div>
            </div>
            <div class="row">
              <div>
                <label for="notify_mode">Notification mode</label>
                <select id="notify_mode">
                  <option value="matched" selected>Only matched posts</option>
                  <option value="all">Every new obtained post</option>
                </select>
              </div>
            </div>
            <div class="row">
              <div>
                <label for="monitor_scroll_times">Scroll times per refresh</label>
                <input id="monitor_scroll_times" type="number" min="0" max="20" step="1" value="{escape(default_scroll_times)}">
              </div>
              <div>
                <label for="monitor_scroll_jitter_min">Minimum scroll wait</label>
                <input id="monitor_scroll_jitter_min" type="number" min="0" max="300" step="1" value="{escape(default_scroll_jitter_min)}">
              </div>
            </div>
            <div class="row">
              <div>
                <label for="monitor_scroll_jitter_max">Maximum scroll wait</label>
                <input id="monitor_scroll_jitter_max" type="number" min="0" max="300" step="1" value="{escape(default_scroll_jitter_max)}">
              </div>
            </div>
            <div class="button-row">
              <button type="button" onclick="startMonitor()">Start monitor</button>
              <button class="danger" type="button" onclick="stopSelectedJob()">Stop selected log job</button>
            </div>
          </div>
          <div id="run_status" class="status-line"></div>
        </section>
    </div>

      <section class="log-panel">
        <h2>Log Monitor</h2>
        <div class="log-toolbar">
          {_render_log_select(job_options)}
          <button class="secondary" type="button" onclick="refreshLog()">Refresh</button>
        </div>
        <pre id="log_output">Loading log...</pre>
      </section>
  </main>
  <script>
    const groupMap = {group_map_json};
    let autoSelectedRunningLog = false;
    let progressTimer = null;

    function value(id) {{
      return document.getElementById(id).value;
    }}

    async function postJson(url, payload) {{
      const response = await fetch(url, {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify(payload)
      }});
      return await response.json();
    }}

    async function saveSettings() {{
      const result = await postJson('/control/settings', {{
        min_area_sqm: Number(value('min_area_sqm')),
        max_rent_thb: Number(value('max_rent_thb')),
        area_operator: value('area_operator'),
        rent_operator: value('rent_operator'),
        jitter_seconds_min: Number(value('jitter_seconds_min')),
        jitter_seconds_max: Number(value('jitter_seconds_max'))
      }});
      document.getElementById('settings_status').textContent = result.message || 'Settings saved.';
    }}

    async function runFakeRunner() {{
      const result = await postJson('/control/run', {{job: 'fake_runner'}});
      document.getElementById('fake_status').textContent = result.message;
      if (result.key) {{
        addLogOption(result.key);
        document.getElementById('log_key').value = result.key;
      }}
      refreshLog();
    }}

    async function runGroupReader() {{
      const accountName = value('account_name');
      const groupName = value('group_name');
      const result = await postJson('/control/run', {{
        job: 'group_reader',
        account_name: accountName,
        group_name: groupName,
        notify_mode: value('scan_notify_mode'),
        scroll_times: Number(value('scan_scroll_times')),
        scroll_jitter_min: Number(value('scan_scroll_jitter_min')),
        scroll_jitter_max: Number(value('scan_scroll_jitter_max'))
      }});
      document.getElementById('scan_status').textContent = result.message;
      if (result.key) {{
        addLogOption(result.key);
        document.getElementById('log_key').value = result.key;
      }}
      refreshLog();
    }}

    async function startMonitor() {{
      const accountName = value('account_name');
      const groupName = value('group_name');
      const result = await postJson('/control/run', {{
        job: 'monitor',
        account_name: accountName,
        group_name: groupName,
        duration_minutes: Number(value('duration_minutes')),
        poll_seconds: Number(value('poll_seconds')),
        notify_mode: value('notify_mode'),
        scroll_times: Number(value('monitor_scroll_times')),
        scroll_jitter_min: Number(value('monitor_scroll_jitter_min')),
        scroll_jitter_max: Number(value('monitor_scroll_jitter_max'))
      }});
      document.getElementById('run_status').textContent = result.message;
      if (result.key) {{
        addLogOption(result.key);
        document.getElementById('log_key').value = result.key;
        if (result.ok) {{
          startProgress(result.key, Number(value('duration_minutes')) * 60);
        }}
      }}
      refreshLog();
    }}

    async function stopSelectedJob() {{
      const key = value('log_key');
      const result = await postJson('/control/stop', {{key}});
      document.getElementById('run_status').textContent = result.message;
      clearProgress();
      refreshLog();
    }}

    function updateGroups() {{
      const accountName = value('account_name');
      const groupSelect = document.getElementById('group_name');
      const groups = groupMap[accountName] || [];
      groupSelect.innerHTML = '';
      for (const group of groups) {{
        const option = document.createElement('option');
        option.value = group.name;
        option.textContent = group.name;
        groupSelect.appendChild(option);
      }}
      updateSelectedGroupRuntime();
    }}

    function updateSelectedGroupRuntime() {{
      const accountName = value('account_name');
      const groupName = value('group_name');
      const groups = groupMap[accountName] || [];
      const selected = groups.find((group) => group.name === groupName);
      if (selected && selected.poll_seconds) {{
        document.getElementById('poll_seconds').value = selected.poll_seconds;
      }}
    }}

    function addLogOption(key) {{
      const select = document.getElementById('log_key');
      for (const option of select.options) {{
        if (option.value === key) return;
      }}
      const option = document.createElement('option');
      option.value = key;
      option.textContent = `${{key}} - ${{new Date().toLocaleString()}}`;
      select.appendChild(option);
    }}

    async function refreshLog() {{
      const key = value('log_key');
      const response = await fetch('/control/logs?key=' + encodeURIComponent(key));
      const output = document.getElementById('log_output');
      output.textContent = await response.text();
      output.scrollTop = output.scrollHeight;
    }}

    function refreshPage() {{
      window.location.reload();
    }}

    function formatDuration(totalSeconds) {{
      const seconds = Math.max(0, Math.floor(totalSeconds));
      const h = String(Math.floor(seconds / 3600)).padStart(2, '0');
      const m = String(Math.floor((seconds % 3600) / 60)).padStart(2, '0');
      const s = String(seconds % 60).padStart(2, '0');
      return `${{h}}:${{m}}:${{s}}`;
    }}

    function startProgress(key, durationSeconds) {{
      const payload = {{
        key,
        startedAt: Date.now(),
        durationSeconds: Math.max(1, Math.floor(durationSeconds))
      }};
      localStorage.setItem('fb_monitor_progress', JSON.stringify(payload));
      renderProgress();
    }}

    function clearProgress() {{
      localStorage.removeItem('fb_monitor_progress');
      renderProgress();
    }}

    function renderProgress() {{
      const progress = document.getElementById('monitor_progress');
      const countdown = document.getElementById('monitor_countdown');
      const label = document.getElementById('monitor_progress_label');
      if (!progress || !countdown || !label) return;

      let payload = null;
      try {{
        payload = JSON.parse(localStorage.getItem('fb_monitor_progress') || 'null');
      }} catch (error) {{
        payload = null;
      }}

      if (!payload || !payload.startedAt || !payload.durationSeconds) {{
        progress.value = 0;
        countdown.textContent = 'No active monitor session';
        label.textContent = '0%';
        return;
      }}

      const elapsed = Math.max(0, Math.floor((Date.now() - payload.startedAt) / 1000));
      const remaining = Math.max(0, payload.durationSeconds - elapsed);
      const percent = Math.min(100, Math.round((elapsed / payload.durationSeconds) * 100));
      progress.value = percent;
      countdown.textContent = `${{payload.key}} remaining ${{formatDuration(remaining)}}`;
      label.textContent = `${{percent}}%`;
      if (remaining <= 0) {{
        localStorage.removeItem('fb_monitor_progress');
      }}
    }}

    async function updateProcessStatus() {{
      const response = await fetch('/control/status');
      const data = await response.json();
      const running = Object.entries(data.jobs || {{}}).filter((entry) => entry[1].running);
      const strip = document.getElementById('process_strip');
      const text = document.getElementById('process_status_text');
      if (!strip || !text) return;
      if (running.length === 0) {{
        strip.className = 'process-strip idle';
        text.textContent = 'No process running';
        autoSelectedRunningLog = false;
        clearProgress();
        return;
      }}
      strip.className = 'process-strip running';
      text.textContent = 'Running: ' + running.map((entry) => `${{entry[0]}} (PID ${{entry[1].pid || '-'}})`).join(', ');
      const logSelect = document.getElementById('log_key');
      if (logSelect && !autoSelectedRunningLog) {{
        addLogOption(running[0][0]);
        logSelect.value = running[0][0];
        autoSelectedRunningLog = true;
        refreshLog();
      }}
    }}

    document.getElementById('account_name').addEventListener('change', updateGroups);
    document.getElementById('group_name').addEventListener('change', updateSelectedGroupRuntime);
    setInterval(refreshLog, 2500);
    setInterval(updateProcessStatus, 2500);
    progressTimer = setInterval(renderProgress, 1000);
    renderProgress();
    updateSelectedGroupRuntime();
    updateProcessStatus().then(refreshLog);
  </script>
</body>
</html>"""


def _render_operator_select(element_id: str, selected_operator: str) -> str:
    options = []
    for operator in (">", ">=", "<", "<=", "=="):
        selected = " selected" if operator == selected_operator else ""
        options.append(f'<option value="{escape(operator)}"{selected}>{escape(operator)}</option>')
    return f'<select id="{escape(element_id)}">{"".join(options)}</select>'


def _render_process_strip() -> str:
    return """
    <div id="process_strip" class="process-strip idle">
      <span id="process_status_text">Checking process status...</span>
      <button type="button" class="secondary" onclick="refreshPage()">Refresh</button>
    </div>"""


def _render_account_select(accounts: list[dict[str, Any]], selected_account: str) -> str:
    options = []
    for account in accounts:
        name = str(account.get("name") or "")
        selected = " selected" if name == selected_account else ""
        options.append(f'<option value="{escape(name)}"{selected}>{escape(name)}</option>')
    return f'<select id="account_name">{"".join(options)}</select>'


def _render_group_select(accounts: list[dict[str, Any]], selected_group: str) -> str:
    options = []
    if accounts:
        for group in accounts[0].get("groups", []):
            name = str(group.get("name") or "")
            url = str(group.get("url") or "")
            selected = " selected" if name == selected_group else ""
            options.append(f'<option value="{escape(name)}"{selected}>{escape(name)}</option>')
    return f'<select id="group_name">{"".join(options)}</select>'


def _render_log_select(job_options: list[str]) -> str:
    options = []
    for key in job_options:
        options.append(f'<option value="{escape(key)}">{escape(_log_option_label(key))}</option>')
    return f'<select id="log_key" aria-label="Log file">{"".join(options)}</select>'


def _log_option_label(key: str) -> str:
    path = _log_path(key)
    if not path.exists():
        return key
    modified_at = datetime.fromtimestamp(path.stat().st_mtime).strftime("%Y-%m-%d %H:%M:%S")
    return f"{key} - {modified_at}"


def build_group_map_json(accounts: list[dict[str, Any]]) -> str:
    data = {}
    for account in accounts:
        account_name = str(account.get("name") or "")
        data[account_name] = [
            {
                "name": str(group.get("name") or ""),
                "url": str(group.get("url") or ""),
                "poll_seconds": int(group.get("poll_seconds") or 20),
            }
            for group in account.get("groups", [])
        ]
    return json.dumps(data, ensure_ascii=False)


def _save_config(config: dict[str, Any]) -> None:
    with Path("config.yaml").open("w", encoding="utf-8") as file:
        yaml.safe_dump(config, file, allow_unicode=True, sort_keys=False)


def _job_key(job: str, account_name: str, group_name: str) -> str:
    return "__".join([_safe_key_part(job), _safe_key_part(account_name), _safe_key_part(group_name)])


def _login_key(account_name: str) -> str:
    return "__".join([_safe_key_part("login"), _safe_key_part(account_name)])


def _safe_key_part(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", value)


def _log_path(key: str) -> Path:
    return CONTROL_LOG_DIR / f"{_safe_key_part(key)}.log"


def _pid_path(key: str) -> Path:
    return CONTROL_LOG_DIR / f"{_safe_key_part(key)}.pid"


def _job_is_running(key: str) -> bool:
    process = RUNNING_PROCESSES.get(key)
    if process and process.poll() is None:
        return True
    pid = _read_pid(key)
    return _pid_exists(pid) if pid is not None else False


def _running_account_job(account_name: str) -> str | None:
    account_part = _safe_key_part(account_name)
    keys = set(RUNNING_PROCESSES.keys())
    keys.update(pid_file.stem for pid_file in CONTROL_LOG_DIR.glob("*.pid"))
    for key in sorted(keys):
        parts = key.split("__")
        if account_part in parts and _job_is_running(key):
            return key
    return None


def _start_logged_process(key: str, label: str, command: list[str]) -> subprocess.Popen[Any]:
    log_path = _log_path(key)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_file = log_path.open("a", encoding="utf-8")
    log_file.write(f"\n\n=== {label} started at {_now_text()} ===\n")
    log_file.flush()

    environment = os.environ.copy()
    environment["PYTHONIOENCODING"] = "utf-8"

    try:
        process = subprocess.Popen(
            command,
            cwd=Path.cwd(),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=environment,
            text=True,
        )
    finally:
        log_file.close()
    RUNNING_PROCESSES[key] = process
    _pid_path(key).write_text(str(process.pid), encoding="utf-8")
    return process


def _read_pid(key: str) -> int | None:
    path = _pid_path(key)
    if not path.exists():
        return None
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except ValueError:
        return None


def _terminate_pid(pid: int) -> bool:
    try:
        os.kill(pid, 15)
        return True
    except OSError:
        return False


def _pid_exists(pid: int | None) -> bool:
    if pid is None:
        return False
    if os.name == "nt":
        try:
            import ctypes

            process_query_limited_information = 0x1000
            handle = ctypes.windll.kernel32.OpenProcess(
                process_query_limited_information,
                False,
                int(pid),
            )
            if handle:
                ctypes.windll.kernel32.CloseHandle(handle)
                return True
            return False
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _append_log(key: str, text: str) -> None:
    path = _log_path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as file:
        file.write(text)


def _tail_log(path: Path, max_bytes: int = 60000) -> str:
    if not path.exists():
        return "No log output yet."

    data = path.read_bytes()
    if len(data) > max_bytes:
        data = data[-max_bytes:]
    return data.decode("utf-8", errors="replace")


def _now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _render_page(
    *,
    rows: list[sqlite3.Row],
    status_counts: dict[str, int],
    groups: list[str],
    selected_status: str | None,
    selected_group: str | None,
    database_path: str,
    classifier: dict[str, Any],
) -> str:
    total = sum(status_counts.values())
    matched = status_counts.get("MATCHED", 0)
    active_filters = _active_filter_text(selected_status, selected_group)
    default_min_area = classifier.get("min_area_sqm", 30)
    default_max_rent = classifier.get("max_rent_thb", 12000)

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>fb-monitor dashboard</title>
  <style>
    :root {{
      --bg: #f7f7f4;
      --panel: #ffffff;
      --line: #deded7;
      --text: #1f2523;
      --muted: #68716d;
      --accent: #14745f;
      --accent-soft: #dceee9;
      --warn: #9f5b13;
      --bad: #a13f3f;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      background: var(--bg);
      color: var(--text);
      font-family: Arial, Helvetica, sans-serif;
      font-size: 14px;
      line-height: 1.45;
    }}
    header {{
      border-bottom: 1px solid var(--line);
      background: var(--panel);
      padding: 20px 28px 16px;
    }}
    main {{ padding: 20px 28px 32px; }}
    h1 {{
      margin: 0 0 6px;
      font-size: 24px;
      font-weight: 700;
      letter-spacing: 0;
    }}
    .meta {{
      color: var(--muted);
      display: flex;
      flex-wrap: wrap;
      gap: 12px;
    }}
    .topnav {{
      display: flex;
      gap: 10px;
      margin-top: 14px;
    }}
    .topnav a {{
      border: 1px solid var(--line);
      border-radius: 6px;
      color: var(--text);
      padding: 7px 10px;
      text-decoration: none;
    }}
    .topnav a.active {{
      background: var(--accent-soft);
      border-color: var(--accent);
      color: var(--accent);
      font-weight: 700;
    }}
    .summary {{
      display: flex;
      flex-wrap: wrap;
      gap: 16px;
      margin-bottom: 18px;
      align-items: flex-end;
    }}
    .metric {{
      min-width: 140px;
      padding: 0 18px 0 0;
      border-right: 1px solid var(--line);
    }}
    .metric:last-child {{ border-right: 0; }}
    .metric strong {{
      display: block;
      font-size: 26px;
      line-height: 1.1;
    }}
    .metric span {{ color: var(--muted); }}
    .filters {{
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      align-items: center;
      margin: 0 0 18px;
    }}
    .filter-link, select, button {{
      min-height: 36px;
      border: 1px solid var(--line);
      background: var(--panel);
      color: var(--text);
      border-radius: 6px;
      padding: 8px 10px;
      text-decoration: none;
      font: inherit;
    }}
    .filter-link.active {{
      border-color: var(--accent);
      background: var(--accent-soft);
      color: var(--accent);
      font-weight: 700;
    }}
    select {{ min-width: 180px; }}
    button {{
      background: var(--accent);
      border-color: var(--accent);
      color: #fff;
      cursor: pointer;
    }}
    .clear {{ color: var(--muted); }}
    table {{
      width: 100%;
      border-collapse: collapse;
      background: var(--panel);
      border: 1px solid var(--line);
    }}
    th, td {{
      border-bottom: 1px solid var(--line);
      padding: 10px;
      text-align: left;
      vertical-align: top;
    }}
    th {{
      color: var(--muted);
      font-size: 12px;
      text-transform: uppercase;
      letter-spacing: .04em;
      background: #fbfbf8;
    }}
    tr:last-child td {{ border-bottom: 0; }}
    tr.row-matched {{ background: #f0faf5; }}
    tr.row-error {{ background: #fff1f1; }}
    tr.row-missing {{ background: #fff8ea; }}
    tr.row-not-matched {{ background: #f8f8f5; }}
    tr.row-filter-pass {{
      background: #dff7eb !important;
      box-shadow: inset 4px 0 0 #0f8f5f;
    }}
    th button.sort-button {{
      background: transparent;
      border: 0;
      color: inherit;
      cursor: pointer;
      font: inherit;
      font-weight: 700;
      min-height: 0;
      padding: 0;
      text-align: left;
    }}
    .table-tools {{
      align-items: center;
      display: flex;
      flex-wrap: wrap;
      gap: 10px;
      margin: 0 0 12px;
    }}
    .table-tools input {{ min-width: 180px; width: 220px; }}
    .table-tools input[type="search"] {{ min-width: 260px; width: 320px; }}
    .visible-count {{ color: var(--muted); }}
    .text-cell {{
      width: 48%;
      min-width: 420px;
    }}
    .post-text {{
      white-space: pre-wrap;
      overflow-wrap: anywhere;
    }}
    details.post-details summary {{
      cursor: pointer;
      color: var(--accent);
      font-weight: 700;
      margin-bottom: 6px;
    }}
    details.post-details[open] summary {{
      margin-bottom: 10px;
    }}
    .status {{
      display: inline-block;
      padding: 3px 7px;
      border-radius: 999px;
      background: #eeeeea;
      color: var(--muted);
      font-size: 12px;
      font-weight: 700;
      white-space: nowrap;
    }}
    .status.MATCHED {{ background: var(--accent-soft); color: var(--accent); }}
    .status.ERROR {{ background: #f2dcdc; color: var(--bad); }}
    .status.MISSING_AREA,
    .status.MISSING_RENT,
    .status.MISSING_AREA_AND_RENT {{ background: #f4eadc; color: var(--warn); }}
    .number {{ white-space: nowrap; }}
    .delete-button {{
      background: var(--bad);
      border-color: var(--bad);
      color: #fff;
      white-space: nowrap;
    }}
    .empty {{
      padding: 36px;
      background: var(--panel);
      border: 1px solid var(--line);
      color: var(--muted);
    }}
    @media (max-width: 900px) {{
      header, main {{ padding-left: 16px; padding-right: 16px; }}
      table, thead, tbody, th, td, tr {{ display: block; }}
      thead {{ display: none; }}
      tr {{ border-bottom: 1px solid var(--line); padding: 8px 0; }}
      td {{ border-bottom: 0; padding: 6px 10px; }}
      td::before {{
        content: attr(data-label);
        display: block;
        color: var(--muted);
        font-size: 12px;
        margin-bottom: 2px;
      }}
      .text-cell {{ width: auto; min-width: 0; }}
    }}
  </style>
</head>
<body>
  <header>
    <h1>fb-monitor</h1>
    <div class="meta">
      <span>Database: {escape(database_path)}</span>
      <span>{escape(active_filters)}</span>
    </div>
    {_render_nav("posts")}
    {_render_process_strip()}
  </header>
  <main>
    <section class="summary" aria-label="Post summary">
      <div class="metric"><strong>{total}</strong><span>Total posts</span></div>
      <div class="metric"><strong>{matched}</strong><span>Matched posts</span></div>
      <div class="metric"><strong>{len(rows)}</strong><span>Visible rows</span></div>
    </section>

    {_render_filters(status_counts, groups, selected_status, selected_group)}
    <div class="table-tools">
      <input id="post_search" type="search" placeholder="Search posts" oninput="filterPosts()">
      <input id="area_filter" type="number" min="0" step="0.1" value="{escape(default_min_area)}" placeholder="Minimum area">
      <input id="rent_filter" type="number" min="0" step="1" value="{escape(default_max_rent)}" placeholder="Maximum rent">
      <button type="button" onclick="applyNumericFilters()">Apply rent/area</button>
      <button type="button" onclick="clearNumericFilters()">Clear numeric filters</button>
      <span id="visible_count" class="visible-count"></span>
    </div>

    {_render_posts_table(rows)}
  </main>
  <script>
    function refreshPage() {{
      window.location.reload();
    }}

    async function updateProcessStatus() {{
      const response = await fetch('/control/status');
      const data = await response.json();
      const running = Object.entries(data.jobs || {{}}).filter((entry) => entry[1].running);
      const strip = document.getElementById('process_strip');
      const text = document.getElementById('process_status_text');
      if (!strip || !text) return;
      if (running.length === 0) {{
        strip.className = 'process-strip idle';
        text.textContent = 'No process running';
        return;
      }}
      strip.className = 'process-strip running';
      text.textContent = 'Running: ' + running.map((entry) => `${{entry[0]}} (PID ${{entry[1].pid || '-'}})`).join(', ');
    }}

    setInterval(updateProcessStatus, 2500);
    updateProcessStatus();

    function normalizeCellText(row, index) {{
      return (row.children[index]?.innerText || '').trim().toLowerCase();
    }}

    let numericFilterActive = false;

    function filterPosts() {{
      const query = document.getElementById('post_search').value.trim().toLowerCase();
      const minArea = Number(document.getElementById('area_filter').value);
      const maxRent = Number(document.getElementById('rent_filter').value);
      const hasAreaFilter = numericFilterActive && document.getElementById('area_filter').value !== '';
      const hasRentFilter = numericFilterActive && document.getElementById('rent_filter').value !== '';
      const rows = Array.from(document.querySelectorAll('#posts_body tr'));
      let visible = 0;
      let filterMatches = 0;
      for (const row of rows) {{
        const textMatched = row.innerText.toLowerCase().includes(query);
        const area = Number(row.dataset.area || '0');
        const rent = Number(row.dataset.rent || '0');
        const areaPassed = !hasAreaFilter || (area > 0 && area >= minArea);
        const rentPassed = !hasRentFilter || (rent > 0 && rent <= maxRent);
        const numericMatched = areaPassed && rentPassed;
        row.classList.toggle('row-filter-pass', numericMatched && (hasAreaFilter || hasRentFilter));
        row.dataset.filterRank = numericMatched ? '0' : '1';
        row.style.display = textMatched ? '' : 'none';
        if (textMatched) visible += 1;
        if (textMatched && numericMatched && (hasAreaFilter || hasRentFilter)) filterMatches += 1;
      }}
      if (numericFilterActive) {{
        sortFilterMatchesFirst();
      }}
      const suffix = numericFilterActive ? `, ${{filterMatches}} pass rent/area` : '';
      document.getElementById('visible_count').textContent = `${{visible}} visible${{suffix}}`;
    }}

    function sortFilterMatchesFirst() {{
      const body = document.getElementById('posts_body');
      const rows = Array.from(body.querySelectorAll('tr'));
      rows.sort((a, b) => Number(a.dataset.filterRank || '1') - Number(b.dataset.filterRank || '1'));
      for (const row of rows) body.appendChild(row);
    }}

    function clearNumericFilters() {{
      numericFilterActive = false;
      document.getElementById('area_filter').value = '';
      document.getElementById('rent_filter').value = '';
      filterPosts();
    }}

    function applyNumericFilters() {{
      numericFilterActive = true;
      filterPosts();
    }}

    async function deletePost(id) {{
      if (!confirm('Delete this record?')) return;
      const response = await fetch('/posts/delete', {{
        method: 'POST',
        headers: {{'Content-Type': 'application/json'}},
        body: JSON.stringify({{id}})
      }});
      const result = await response.json();
      if (!result.ok) {{
        alert(result.message || 'Could not delete record.');
        return;
      }}
      const row = document.querySelector(`tr[data-post-id="${{id}}"]`);
      if (row) row.remove();
      filterPosts();
    }}

    function sortPosts(index, type) {{
      const body = document.getElementById('posts_body');
      const rows = Array.from(body.querySelectorAll('tr'));
      const current = body.dataset.sortIndex === String(index) ? body.dataset.sortDir : 'desc';
      const nextDir = current === 'asc' ? 'desc' : 'asc';
      body.dataset.sortIndex = String(index);
      body.dataset.sortDir = nextDir;
      rows.sort((a, b) => {{
        let av = normalizeCellText(a, index);
        let bv = normalizeCellText(b, index);
        if (type === 'number') {{
          av = Number(av.replace(/[^0-9.-]/g, '')) || 0;
          bv = Number(bv.replace(/[^0-9.-]/g, '')) || 0;
        }}
        if (av < bv) return nextDir === 'asc' ? -1 : 1;
        if (av > bv) return nextDir === 'asc' ? 1 : -1;
        return 0;
      }});
      for (const row of rows) body.appendChild(row);
      filterPosts();
    }}

    filterPosts();
  </script>
</body>
</html>"""


def _render_filters(
    status_counts: dict[str, int],
    groups: list[str],
    selected_status: str | None,
    selected_group: str | None,
) -> str:
    status_links = [_filter_link("All", None, selected_status, selected_group, sum(status_counts.values()))]
    for status, count in status_counts.items():
        status_links.append(_filter_link(status, status, selected_status, selected_group, count))

    group_options = ['<option value="">All groups</option>']
    for group in groups:
        selected = " selected" if group == selected_group else ""
        group_options.append(f'<option value="{escape(group)}"{selected}>{escape(group)}</option>')

    status_html = "\n      ".join(status_links)
    options_html = "\n          ".join(group_options)
    selected_status_input = f'<input type="hidden" name="status" value="{escape(selected_status)}">' if selected_status else ""

    return f"""
    <nav class="filters" aria-label="Status filters">
      {status_html}
    </nav>
    <form class="filters" method="get" action="/posts">
      {selected_status_input}
      <select name="group_name" aria-label="Group">
          {options_html}
      </select>
      <button type="submit">Apply filter</button>
      <a class="clear" href="/posts">Clear filters</a>
    </form>"""


def _filter_link(
    label: str,
    status: str | None,
    selected_status: str | None,
    selected_group: str | None,
    count: int,
) -> str:
    query: dict[str, str] = {}
    if status:
        query["status"] = status
    if selected_group:
        query["group_name"] = selected_group
    href = "/posts" + (f"?{urlencode(query)}" if query else "")
    active = " active" if status == selected_status else ""
    if status is None and selected_status is None:
        active = " active"
    return f'<a class="filter-link{active}" href="{escape(href)}">{escape(label)} ({count})</a>'


def _render_posts_table(rows: list[sqlite3.Row]) -> str:
    if not rows:
        return '<div class="empty">No posts found for the selected filters.</div>'

    body = "\n".join(_render_post_row(row) for row in rows)
    return f"""
    <table>
      <thead>
        <tr>
          <th><button class="sort-button" type="button" onclick="sortPosts(0, 'text')">Status</button></th>
          <th><button class="sort-button" type="button" onclick="sortPosts(1, 'text')">Category</button></th>
          <th><button class="sort-button" type="button" onclick="sortPosts(2, 'text')">Group</button></th>
          <th><button class="sort-button" type="button" onclick="sortPosts(3, 'number')">Area</button></th>
          <th><button class="sort-button" type="button" onclick="sortPosts(4, 'number')">Rent</button></th>
          <th><button class="sort-button" type="button" onclick="sortPosts(5, 'number')">Confidence</button></th>
          <th><button class="sort-button" type="button" onclick="sortPosts(6, 'text')">Post text</button></th>
          <th>Open link</th>
          <th><button class="sort-button" type="button" onclick="sortPosts(8, 'text')">Obtained at</button></th>
          <th><button class="sort-button" type="button" onclick="sortPosts(9, 'text')">Processed at</button></th>
          <th>Delete</th>
        </tr>
      </thead>
      <tbody id="posts_body">
        {body}
      </tbody>
    </table>"""


def _render_post_row(row: sqlite3.Row) -> str:
    status = str(row["status"])
    listing_category = str(row["listing_category"] or "rent")
    group_name = str(row["group_name"] or "")
    account_name = str(row["account_name"] or "")
    first_seen_at = _format_local_time(row["first_seen_at"])
    processed_at = _format_local_time(row["processed_at"])
    post_text = str(row["post_text"] or "")
    link = row["post_url"] or row["group_url"]
    text_html = _render_post_text(post_text)
    link_html = f'<a href="{escape(str(link))}" target="_blank" rel="noreferrer">Open link</a>' if link else "-"
    row_class = _status_row_class(status)
    area_value = "" if row["area_sqm"] is None else f"{float(row['area_sqm']):g}"
    rent_value = "" if row["rent_thb"] is None else str(int(row["rent_thb"]))
    record_id = int(row["id"])

    return f"""
        <tr class="{row_class}" data-post-id="{record_id}" data-area="{escape(area_value)}" data-rent="{escape(rent_value)}" data-filter-rank="1">
          <td data-label="Status"><span class="status {escape(status)}">{escape(status)}</span></td>
          <td data-label="Category">{escape(listing_category)}</td>
          <td data-label="Group">{escape(group_name)}<br><span class="meta">{escape(account_name)}</span></td>
          <td data-label="Area" class="number">{_format_area(row["area_sqm"])}</td>
          <td data-label="Rent" class="number">{_format_rent(row["rent_thb"])}</td>
          <td data-label="Confidence" class="number">{float(row["confidence"] or 0):.2f}</td>
          <td data-label="Post text" class="text-cell">{text_html}</td>
          <td data-label="Open link" class="number">{link_html}</td>
          <td data-label="Obtained at" class="number">{escape(first_seen_at)}</td>
          <td data-label="Processed at" class="number">{escape(processed_at)}</td>
          <td data-label="Delete"><button class="delete-button" type="button" onclick="deletePost({record_id})">Delete</button></td>
        </tr>"""


def _format_area(value: Any) -> str:
    if value is None:
        return "-"
    return f"{float(value):g} sqm"


def _status_row_class(status: str) -> str:
    if status == "MATCHED":
        return "row-matched"
    if status == "ERROR":
        return "row-error"
    if status == "SELL":
        return "row-not-matched"
    if status.startswith("MISSING_"):
        return "row-missing"
    return "row-not-matched"


def _render_post_text(post_text: str, preview_words: int = 24) -> str:
    words = post_text.split()
    full_text = escape(post_text)

    if len(words) <= preview_words:
        return f'<div class="post-text">{full_text}</div>'

    preview = " ".join(words[:preview_words])
    return (
        '<details class="post-details">'
        f'<summary>{escape(preview)}...</summary>'
        f'<div class="post-text">{full_text}</div>'
        '</details>'
    )


def _format_rent(value: Any) -> str:
    if value is None:
        return "-"
    return f"{int(value):,} THB"


def _format_local_time(value: Any) -> str:
    if not value:
        return "-"
    text = str(value)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text


def _active_filter_text(status: str | None, group_name: str | None) -> str:
    parts = []
    if status:
        parts.append(f"Status: {status}")
    if group_name:
        parts.append(f"Group: {group_name}")
    return "Filters: " + ", ".join(parts) if parts else "Filters: none"


def escape(value: Any) -> str:
    return html.escape(str(value), quote=True)
