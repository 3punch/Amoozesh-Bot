"""بارگذاری دانش تقطیرشده (distilled_professors.json) برای مدل‌های کوچک.

این فایل خروجیِ یک‌بارهٔ distill.py است و در زمان پاسخ فقط خوانده می‌شود.
وجودش اختیاری است؛ اگر نباشد، ربات دقیقاً مثل قبل از متن خام استفاده می‌کند.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

CACHE: dict | None = None
PATH = Path(os.getenv("DISTILLED_DATA", "distilled_professors.json"))


def load() -> dict:
    global CACHE
    if CACHE is not None:
        return CACHE
    try:
        if PATH.is_file():
            data = json.loads(PATH.read_text(encoding="utf-8"))
            CACHE = data.get("profiles", {}) if isinstance(data, dict) else {}
        else:
            CACHE = {}
    except (OSError, ValueError):
        CACHE = {}
    return CACHE


def profile(name: str) -> dict | None:
    profiles = load()
    return profiles.get(name)


PLACEHOLDERS = ("اطلاعات کافی نیست", "توضیح کوتاه", "داده کم")


def _real(value) -> bool:
    return bool(value) and isinstance(value, str) and not any(p in value for p in PLACEHOLDERS)


def compact_block(names: list[str], max_chars: int = 2200) -> str:
    """خلاصه‌ی فشردهٔ قابل استناد برای یک یا چند استاد (مناسب برای 2B)."""
    profiles = load()
    blocks = []
    for name in names:
        p = profiles.get(name)
        if not isinstance(p, dict):
            continue
        parts = [f"«{name}»"]
        if p.get("summary"):
            parts.append(f"  جمع‌بندی: {p['summary']}")
        aspects = []
        for key, label in (
            ("grading", "نمره"),
            ("attendance", "حضور"),
            ("teaching", "تدریس"),
            ("exam", "امتحان"),
        ):
            value = p.get(key)
            if _real(value):
                aspects.append(f"{label}: {value}")
        if aspects:
            parts.append("  " + " · ".join(aspects))
        if p.get("sentiment") and p.get("sentiment") != "داده کم":
            parts.append(
                f"  گرایش نظرات: {p['sentiment']} (مثبت {p.get('positive', 0)} / منفی {p.get('negative', 0)})"
            )
        evidence = p.get("evidence") or []
        if evidence:
            parts.append("  شواهد: " + "؛ ".join(str(x)[:120] for x in evidence[:4]))
        blocks.append("\n".join(parts))
    result = "\n\n".join(blocks)
    return result[:max_chars].rstrip()
