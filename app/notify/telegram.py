from __future__ import annotations

from datetime import datetime
from typing import Any

from app.config import get_env_value

try:
    import requests
except ImportError:  # pragma: no cover - dependency is listed in requirements.txt
    requests = None


STATUS_TO_NOTIFY_KEY = {
    "MATCHED": "matched",
    "NOT_MATCHED": "not_matched",
    "MISSING_AREA": "missing_area",
    "MISSING_RENT": "missing_rent",
    "MISSING_AREA_AND_RENT": "missing_area_and_rent",
    "SELL": "not_matched",
    "ERROR": "error",
}


def notify_post(
    config: dict[str, Any],
    post: dict[str, Any],
    result: dict[str, Any],
    *,
    force: bool = False,
) -> bool:
    telegram_config = config.get("telegram", {})
    if not telegram_config.get("enabled", False):
        return False

    if not force:
        status = str(result.get("status", "ERROR"))
        notify_key = STATUS_TO_NOTIFY_KEY.get(status)
        if not notify_key or not config.get("notify", {}).get(notify_key, False):
            return False

    bot_token = get_env_value(telegram_config.get("bot_token_env"))
    chat_id = get_env_value(telegram_config.get("chat_id_env"))
    if not bot_token or not chat_id:
        print("Telegram is enabled, but token or chat ID is missing.")
        return False

    message = format_post_message(post, result)
    return send_telegram_message(bot_token, chat_id, message)


def send_telegram_message(bot_token: str, chat_id: str, text: str) -> bool:
    if requests is None:
        print("Telegram notification skipped because requests is not installed.")
        return False

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": True,
    }

    try:
        response = requests.post(url, json=payload, timeout=15)
        if response.status_code >= 400:
            print(f"Telegram notification failed: HTTP {response.status_code} {response.text[:200]}")
            return False
        return True
    except requests.RequestException as exc:
        print(f"Telegram notification failed: {exc}")
        return False


def notify_system_message(config: dict[str, Any], text: str) -> bool:
    telegram_config = config.get("telegram", {})
    if not telegram_config.get("enabled", False):
        return False

    bot_token = get_env_value(telegram_config.get("bot_token_env"))
    chat_id = get_env_value(telegram_config.get("chat_id_env"))
    if not bot_token or not chat_id:
        print("Telegram is enabled, but token or chat ID is missing.")
        return False

    message = "\n".join(
        [
            "⚠️ FB MONITOR PROCESS NOTICE",
            f"Notification time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            "",
            text,
        ]
    )
    return send_telegram_message(bot_token, chat_id, message)


def format_post_message(post: dict[str, Any], result: dict[str, Any]) -> str:
    text = str(post.get("post_text") or "").strip()
    if len(text) > 1200:
        text = text[:1197] + "..."

    area = result.get("area_sqm")
    rent = result.get("rent_thb")
    confidence = float(result.get("confidence") or 0)
    link = post.get("post_url") or post.get("group_url") or ""
    matched = result.get("status") == "MATCHED"
    classifier = post.get("classifier") or {}
    max_rent = int(classifier.get("max_rent_thb") or 12000)
    min_area = float(classifier.get("min_area_sqm") or 30)
    session_remaining = str(post.get("session_remaining") or "").strip()
    session_line = f"Session remaining: {session_remaining}" if session_remaining else "Session remaining: -"

    title = "MATCHED RENTAL POST" if matched else "FB MONITOR NOTICE"
    signal_lines = _signal_lines(area, rent, min_area, max_rent, matched)

    return "\n".join(
        [
            signal_lines[0],
            signal_lines[1],
            "",
            title,
            f"Notification time: {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
            session_line,
            f"Obtained at: {_format_time(post.get('first_seen_at'))}",
            f"Processed at: {_format_time(post.get('processed_at'))}",
            "",
            f"Area: {_format_area(area)}",
            f"Rent: {_format_rent(rent)}",
            f"Confidence: {confidence:.2f}",
            f"Status: {result.get('status', 'ERROR')}",
            "",
            f"Group: {post.get('group_name', '')}",
            f"Account: {post.get('account_name', '')}",
            "",
            "Text:",
            text,
            "",
            "Link:",
            str(link),
        ]
    )


def _format_area(area: Any) -> str:
    if area is None:
        return "-"
    return f"{float(area):g} sqm"


def _format_rent(rent: Any) -> str:
    if rent is None:
        return "-"
    return f"{int(rent):,} THB/month"


def _signal_lines(area: Any, rent: Any, min_area: float, max_rent: int, matched: bool) -> list[str]:
    if not matched:
        return ["🟣 OUT OF SCOPE", "🟣 Not matched by current rules"]

    rent_score = _rent_score(rent, max_rent)
    area_score = _area_score(area, min_area)
    return [
        f"{_blocks('🟩', rent_score)} Price score: {rent_score}%",
        f"{_blocks('🟥', area_score)} Area score: {area_score}%",
    ]


def _rent_score(rent: Any, max_rent: int) -> int:
    if rent is None or int(rent) <= 0:
        return 0
    return max(0, min(100, round((max_rent / int(rent)) * 100)))


def _area_score(area: Any, min_area: float) -> int:
    if area is None or float(area) <= 0:
        return 20
    return max(20, min(100, round((float(area) / min_area) * 100)))


def _blocks(block: str, score: int) -> str:
    count = max(1, min(5, (score + 19) // 20))
    return block * count


def _format_time(value: Any) -> str:
    if not value:
        return "-"
    text = str(value)
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.strftime("%Y-%m-%d %H:%M:%S")
        return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return text
