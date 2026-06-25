from __future__ import annotations

import re
from typing import Any

from app.classifier.normalizer import normalize_text


AREA_REGEX_LIST = [
    r"(?P<value>\d{1,4}(?:\.\d+)?)\s*ตรม\b",
    r"(?:ขนาด|พื้นที่|area|size)\s*[:\-]?\s*(?P<value>\d{1,4}(?:\.\d+)?)(?:\s*ตรม\b)?",
]

RENT_REGEX_LIST = [
    r"(?:ราคาเช่า|ค่าเช่า|เช่าเพียง|ปล่อยเช่า|ให้เช่า|rent|for rent|ค่าเช่าเริ่มต้น|เพียง)\s*[:\-]?\s*(?:thb\s*)?(?P<value>\d{4,6})(?:\s*(?:บาทเดือน|บาท|บ\.?|thb|month))?",
    r"(?P<value>\d{4,6})\s*(?:บาทเดือน|บาท|บ\.?|thb|month)",
    r"(?:บาท|thb)\s*(?P<value>\d{4,6})",
]

SALE_BLOCK_REGEX = r"(?:ขาย|for sale|ดาวน์|ผ่อน|โอน|กู้|ล้าน|ลบ\.?|million|mb)"
RENT_INTENT_REGEX = r"(?:เช่า|ให้เช่า|ปล่อยเช่า|ค่าเช่า|ราคาเช่า|rent|for rent|บาทเดือน|month)"
AREA_REGEX_LIST[:0] = [
    r"(?P<value>\d{1,4}(?:\.\d+)?)\s*(?:ตรม\.?|ตารางเมตร|sqm|sq\.?\s*m\.?|m2)\b",
    r"(?:ขนาด|พื้นที่|area|size)\s*[:\-]?\s*(?P<value>\d{1,4}(?:\.\d+)?)(?:\s*(?:ตรม\.?|ตารางเมตร|sqm|sq\.?\s*m\.?|m2))?",
]

RENT_REGEX_LIST[:0] = [
    r"(?:ราคาเช่า|ค่าเช่า|ให้เช่า|ปล่อยเช่า|เช่า|rent|for rent)\s*[:\-]?\s*(?:thb|baht|บาท)?\s*(?P<value>\d{4,6})(?:\s*(?:บาทเดือน|บาท/เดือน|บาทต่อเดือน|บาท|บ\.?|thb|baht|month))?",
    r"(?P<value>\d{4,6})\s*(?:บาทเดือน|บาท/เดือน|บาทต่อเดือน|บาท|บ\.?|thb|baht|month)",
    r"(?:บาท|บ\.?|thb|baht)\s*(?P<value>\d{4,6})",
]

SALE_CATEGORY_REGEX = r"(?:ขาย|ขายด่วน|ขายขาดทุน|ปรับราคา|ราคาขาย|ล้าน|ล้านบาท|for sale|sale|sell)"
RENT_CATEGORY_REGEX = r"(?:เช่า|ให้เช่า|ปล่อยเช่า|ค่าเช่า|ราคาเช่า|บาทเดือน|บาท/เดือน|ต่อเดือน|rent|for rent|month)"


def classify_rental_post(
    post_text: str,
    min_area_sqm: float = 30,
    max_rent_thb: int = 12000,
    area_operator: str = ">",
    rent_operator: str = "<",
) -> dict[str, Any]:
    try:
        normalized_text = normalize_text(post_text)
        listing_category = _listing_category(normalized_text)
        area_value, area_evidence = _extract_first_number(AREA_REGEX_LIST, normalized_text, as_float=True)
        if listing_category == "sell":
            rent_value, rent_evidence = None, None
        else:
            rent_value, rent_evidence = _extract_first_number(RENT_REGEX_LIST, normalized_text, as_float=False)

        area_ok = area_value is not None and _compare(float(area_value), area_operator, float(min_area_sqm))
        rent_ok = rent_value is not None and _compare(float(rent_value), rent_operator, float(max_rent_thb))
        sale_blocked = _is_sale_without_rent_intent(normalized_text)

        if listing_category == "sell":
            status = "SELL"
        elif area_value is None and rent_value is None:
            status = "MISSING_AREA_AND_RENT"
        elif area_value is None:
            status = "MISSING_AREA"
        elif rent_value is None:
            status = "MISSING_RENT"
        else:
            status = "MATCHED" if area_ok and rent_ok and not sale_blocked else "NOT_MATCHED"

        matched = status == "MATCHED"

        return {
            "matched": matched,
            "status": status,
            "confidence": _confidence(status, sale_blocked),
            "listing_category": listing_category,
            "area_sqm": float(area_value) if area_value is not None else None,
            "rent_thb": int(rent_value) if rent_value is not None else None,
            "area_ok": bool(area_ok),
            "rent_ok": bool(rent_ok),
            "area_evidence": area_evidence,
            "rent_evidence": rent_evidence,
            "normalized_text": normalized_text,
        }
    except Exception as exc:
        return {
            "matched": False,
            "status": "ERROR",
            "confidence": 0.0,
            "listing_category": "rent",
            "area_sqm": None,
            "rent_thb": None,
            "area_ok": False,
            "rent_ok": False,
            "area_evidence": None,
            "rent_evidence": None,
            "normalized_text": normalize_text(post_text),
            "error": str(exc),
        }


def _extract_first_number(
    patterns: list[str],
    text: str,
    *,
    as_float: bool,
) -> tuple[float | int | None, str | None]:
    for pattern in patterns:
        for match in re.finditer(pattern, text, flags=re.IGNORECASE):
            raw_value = match.group("value")
            if not raw_value:
                continue
            value = float(raw_value) if as_float else int(float(raw_value))
            return value, match.group(0).strip()
    return None, None


def _compare(value: float, operator: str, threshold: float) -> bool:
    if operator == ">":
        return value > threshold
    if operator == ">=":
        return value >= threshold
    if operator == "<":
        return value < threshold
    if operator == "<=":
        return value <= threshold
    if operator in {"=", "=="}:
        return value == threshold
    raise ValueError(f"Unsupported operator: {operator}")


def _is_sale_without_rent_intent(text: str) -> bool:
    has_sale_text = re.search(SALE_BLOCK_REGEX, text, flags=re.IGNORECASE) is not None
    has_rent_text = re.search(RENT_INTENT_REGEX, text, flags=re.IGNORECASE) is not None
    return has_sale_text and not has_rent_text


def _listing_category(text: str) -> str:
    sale_hits = len(re.findall(SALE_CATEGORY_REGEX, text, flags=re.IGNORECASE))
    sale_hits += len(re.findall(SALE_BLOCK_REGEX, text, flags=re.IGNORECASE))
    rent_hits = len(re.findall(RENT_CATEGORY_REGEX, text, flags=re.IGNORECASE))
    rent_hits += len(re.findall(RENT_INTENT_REGEX, text, flags=re.IGNORECASE))

    if sale_hits > 0 and rent_hits == 0:
        return "sell"
    if sale_hits >= 2 and sale_hits > rent_hits:
        return "sell"
    return "rent"


def _confidence(status: str, sale_blocked: bool) -> float:
    if status == "MATCHED":
        return 0.95
    if status == "SELL":
        return 0.70
    if status == "NOT_MATCHED":
        return 0.55 if sale_blocked else 0.80
    if status in {"MISSING_AREA", "MISSING_RENT"}:
        return 0.45
    if status == "MISSING_AREA_AND_RENT":
        return 0.20
    return 0.0
