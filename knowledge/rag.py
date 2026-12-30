"""بازیابی ادعاهای مستند در زمان پاسخ (بدون نیاز به آموزش مجدد مدل).

فهرست `knowledge_index.json` با بررسی mtime به‌صورت گرم بارگذاری می‌شود:
به‌محض جایگزینی فایل، اطلاعات تازه در پاسخ بعدی ظاهر می‌شوند.
ادعاهای تأییدنشده/قدیمی به‌عنوان حقیقت قطعی وارد متن اصلی نمی‌شوند و
تعارض‌ها صریحاً کنار هم نمایش داده می‌شوند.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

DEFAULT_PATH = Path(os.getenv("KNOWLEDGE_INDEX", "knowledge_index.json"))
_CACHE: dict = {"path": None, "mtime": None, "data": None}

ASPECT_KEYWORDS = {
    "grading": ("نمره", "نمره دهی", "نمره‌دهی", "ارفاق", "سختگیر", "دست باز", "رد"),
    "attendance": ("حضور", "غیاب", "حاضری"),
    "teaching": ("تدریس", "درس دادن", "توضیح", "روخونی", "روخوانی", "مسلط"),
    "exam": ("امتحان", "سوال", "میانترم", "میان ترم", "پایانترم", "تست"),
    "behavior": ("اخلاق", "رفتار", "برخورد", "توهین", "خلاق"),
    "resources": ("جزوه", "منبع", "کتاب", "رفرنس", "پاور"),
    "schedule": ("ساعت", "زمان", "کلاس", "روز"),
    "availability": ("کلاس تشکیل", "حذف شده", "ارائه", "داده", "دارد"),
}


def load(path: str | Path | None = None) -> dict:
    target = Path(path) if path else DEFAULT_PATH
    try:
        mtime = target.stat().st_mtime
    except OSError:
        _CACHE.update({"path": None, "mtime": None, "data": None})
        return {}
    if _CACHE["data"] is not None and _CACHE["path"] == str(target) and _CACHE["mtime"] == mtime:
        return _CACHE["data"]
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    profiles = data.get("profiles") if isinstance(data, dict) else None
    result = data if isinstance(profiles, dict) else {}
    _CACHE.update({"path": str(target), "mtime": mtime, "data": result})
    return result


def _norm(text: str) -> str:
    return (
        str(text).translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        .replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
        .lower()
    )


def wanted_aspects(query: str) -> set[str]:
    q = _norm(query)
    return {aspect for aspect, words in ASPECT_KEYWORDS.items() if any(_norm(w) in q for w in words)}


EVIDENCE_LABEL = {"direct": "تجربهٔ مستقیم", "form": "فرم استادشناسی", "hearsay": "شنیده", "other": "سایر"}


def claim_line(claim: dict, label: str = "") -> str:
    src = claim.get("source") or {}
    date = src.get("date", "")
    mid = src.get("message_id", "?")
    conf = claim.get("confidence", 0)
    ev = EVIDENCE_LABEL.get(claim.get("evidence", ""), "")
    prefix = f"[{label}" if label else "["
    ev_part = f" | {ev}" if ev else ""
    return f"{prefix} {date} | پیام #{mid}{ev_part} | اطمینان {conf:.2f}] {claim.get('claim', '')}"


def build_claim_context(query: str, professor_names: list[str], max_chars: int = 2400, path: str | Path | None = None) -> tuple[str, dict]:
    index = load(path)
    if not index or not professor_names:
        return "", {"claims": 0, "conflicts": 0, "sources": []}

    aspects = wanted_aspects(query)
    q = _norm(query)
    blocks: list[str] = []
    stats = {"claims": 0, "conflicts": 0, "sources": []}

    for name in professor_names:
        profile = index.get("profiles", {}).get(name)
        if not profile:
            continue
        verified = profile.get("verified", [])
        conflicting = profile.get("conflicting", [])
        selected = [c for c in verified if not aspects or c.get("aspect") in aspects]
        selected = selected or verified
        selected = selected[:4]
        lines = [f"«{name}» — ادعاهای مستند:"]
        for c in selected:
            lines.append("• " + claim_line(c))
            stats["claims"] += 1
            stats["sources"].append((c.get("source") or {}).get("message_id"))
        # تعارض را هرگز به‌صورت یک طرفه ارائه نکن
        for conflict in profile.get("conflicts", []):
            if aspects and conflict.get("aspect") not in aspects:
                continue
            pos = next((c for c in conflicting if c.get("claim_id") in conflict.get("positive", [])), None)
            neg = next((c for c in conflicting if c.get("claim_id") in conflict.get("negative", [])), None)
            if pos and neg:
                stats["conflicts"] += 1
                lines.append(
                    f"⚠️ تعارض در «{conflict['aspect']}»: "
                    f"{claim_line(pos, 'مثبت')} در برابر {claim_line(neg, 'منفی')}"
                )
        if not selected and not any(c.get("aspect") in aspects for c in conflicting):
            fallback_claims = (profile.get("unverified", []) + profile.get("outdated", []))[:2]
            for c in fallback_claims:
                label = "تأییدنشده" if c.get("status") == "unverified" else "قدیمی"
                lines.append("• " + claim_line(c, label))
        blocks.append("\n".join(lines))

    result = "\n\n".join(blocks)[:max_chars].rstrip()
    return result, stats
