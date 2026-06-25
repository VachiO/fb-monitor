from __future__ import annotations

import html
import re
import unicodedata


THAI_DIGIT_TRANSLATION = str.maketrans("๐๑๒๓๔๕๖๗๘๙", "0123456789")
ZERO_WIDTH_RE = re.compile(r"[\u200b\u200c\u200d\ufeff\u2060]")
NUMBER_COMMA_RE = re.compile(r"(?<=\d),(?=\d)")
K_VALUE_RE = re.compile(r"(?<!\w)(?P<value>\d+(?:\.\d+)?)\s*k\b", re.IGNORECASE)
WHITESPACE_RE = re.compile(r"\s+")


def normalize_text(text: str | None) -> str:
    if text is None:
        return ""

    value = html.unescape(str(text))
    value = unicodedata.normalize("NFKC", value)
    value = value.translate(THAI_DIGIT_TRANSLATION)
    value = ZERO_WIDTH_RE.sub("", value)
    value = NUMBER_COMMA_RE.sub("", value)
    value = K_VALUE_RE.sub(_expand_k_value, value)

    value = value.replace("฿", "บาท")

    replacements = [
        (r"\bsq\.?\s*m\.?\b", "ตรม"),
        (r"\bsqm\b", "ตรม"),
        (r"\bm2\b", "ตรม"),
        (r"ตร\s*\.?\s*ม\.?", "ตรม"),
        (r"ตาราง\s*เมตร", "ตรม"),
        (r"ตารางเมตร", "ตรม"),
        (r"ตาราง", "ตรม"),
        (r"บ\s*\.?\s*/\s*ด\s*\.?", "บาทเดือน"),
        (r"บาท\s*/\s*เดือน", "บาทเดือน"),
        (r"บาท\s*ต่อ\s*เดือน", "บาทเดือน"),
        (r"\bthb\s*/\s*month\b", "บาทเดือน"),
        (r"\bthb\b", "บาท"),
        (r"ต่อ\s*เดือน", "บาทเดือน"),
        (r"เดือน\s*ละ", "บาทเดือน"),
        (r"/\s*เดือน", "บาทเดือน"),
        (r"\bper\s+month\b", "บาทเดือน"),
        (r"\bmonthly\b", "บาทเดือน"),
        (r"/\s*month\b", "บาทเดือน"),
    ]

    for pattern, replacement in replacements:
        value = re.sub(pattern, replacement, value, flags=re.IGNORECASE)

    value = WHITESPACE_RE.sub(" ", value)
    return value.strip()


def _expand_k_value(match: re.Match[str]) -> str:
    number = float(match.group("value"))
    expanded = int(number * 1000)
    return str(expanded)
