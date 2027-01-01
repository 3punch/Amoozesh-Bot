"""بازیابی ادعاهای مستند در زمان پاسخ (بدون نیاز به آموزش مجدد مدل).

فهرست `knowledge_index.json` با بررسی mtime به‌صورت گرم بارگذاری می‌شود:
به‌محض جایگزینی فایل، اطلاعات تازه در پاسخ بعدی ظاهر می‌شوند.
ادعاهای تأییدنشده/قدیمی به‌عنوان حقیقت قطعی وارد متن اصلی نمی‌شوند و
تعارض‌ها صریحاً کنار هم نمایش داده می‌شوند.

قواعد دقت (اضافه‌شده در стабилизация):
- پرسشِ جنبه‌دار (مثلاً امتحان) هرگز به ادعاهای تأییدشده‌ی جنبه‌ی دیگر
  (مثلاً حضور و غیاب) برنمی‌گردد؛ نبودِ شاهد صریحاً اعلام می‌شود.
- ادعایی که نام استاد دیگری را می‌آورد (و آن استاد در پرسش نیست) به‌عنوان
  شاهد این استاد سرو نمی‌شود؛ ادعای پرسش‌گونه هم شاهد نیست.
- ادعای زمان‌حساسِ کهنه در زمان سرو برچسب «قدیمی» می‌گیرد و شاهد جاری نیست.
"""

from __future__ import annotations

import json
import os
import re
from datetime import date, timedelta
from pathlib import Path

DEFAULT_PATH = Path(os.getenv("KNOWLEDGE_INDEX", "knowledge_index.json"))
_CACHE: dict = {"path": None, "mtime": None, "data": None}

# واژه‌های بلند/مشخص با تطبیق زیررشته‌ای امن‌اند؛ واژه‌های کوتاه/عمومی فقط با
# مرز واژه («رد» نباید «برخورد» را بگیرد، «روز» نباید «امروز» را).
ASPECT_KEYWORDS = {
    "grading": ("نمره", "نمره دهی", "نمره‌دهی", "ارفاق", "سختگیر", "دست باز", "رد"),
    "attendance": ("حضور", "غیاب", "حاضری"),
    "teaching": ("تدریس", "درس دادن", "توضیح", "روخونی", "روخوانی", "مسلط"),
    "exam": ("امتحان", "سوال", "میانترم", "میان ترم", "پایانترم", "پایان ترم", "تست", "سوالاش"),
    "behavior": ("اخلاق", "رفتار", "برخورد", "توهین", "خلاق"),
    "resources": ("جزوه", "منبع", "کتاب", "رفرنس", "پاور"),
    "schedule": ("ساعت", "زمان", "روز", "چه موقع"),
    "availability": ("کلاس تشکیل", "حذف شده", "ارائه", "تشکیل"),
}

# این واژه‌ها فقط به‌صورت واژه‌ی کامل شمرده می‌شوند (نه زیررشته).
_BOUNDARY_WORDS = {"رد", "سوال", "تست", "روز", "زمان", "ساعت"}
# «یه سوال دارم» پرسش درباره‌ی ربات است، نه درباره‌ی امتحان.
_META_QUESTION_RE = re.compile(r"(?:یه|یک|چند|چندتا)?\s*سوال\s*(?:دارم|داشتم|بپرسم|کنم|می‌?پرسم)")

# جنبه‌هایی که با گذشت زمان کهنه می‌شوند (همان منطق knowledge/claims.py).
TIME_SENSITIVE = {"schedule", "availability", "exam"}
STALE_AFTER_DAYS = 540  # ~۱۸ ماه؛ هم‌راستا با OUTDATED_BEFORE در claims.py

# اجزای نام که به‌تنهایی نام‌شناس نیستند (همان فهرست deep.NAME_PARTICLES).
_NAME_PARTICLES = {"زاده", "پور", "خان", "آقا", "سید", "میر", "مال", "کهنه", "قزل"}
# پرسش‌های استخراج‌شده به‌جای تجربه: «امتحاناش چطور» شاهد نیست.
_QUESTIONISH_RE = re.compile(
    r"(?:[؟?]\s*$)|(?:\s|^)(?:چطور|چجور|چیه|کیه|کدوم|آیا)(?:\s|$)|(?:\s|^)(?:چطور|چجور|چیه|کیه)\s*$"
)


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
        str(text)
        .translate(str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789"))
        .replace("ي", "ی")
        .replace("ك", "ک")
        .replace("\u200c", " ")
        .lower()
    )


def _keyword_hit(norm_text: str, word: str) -> bool:
    w = _norm(word)
    if w in _BOUNDARY_WORDS:
        return re.search(rf"(?<!\w){re.escape(w)}(?!\w)", norm_text) is not None
    return w in norm_text


def wanted_aspects(query: str) -> set[str]:
    q = _norm(query)
    q = _META_QUESTION_RE.sub(" ", q)
    return {
        aspect
        for aspect, words in ASPECT_KEYWORDS.items()
        if any(_keyword_hit(q, w) for w in words)
    }


def matches_aspects(text: str, aspects: set[str]) -> bool:
    """آیا متن دست‌کم یکی از جنبه‌های خواسته‌شده را پوشش می‌دهد؟"""
    if not aspects:
        return True
    q = _norm(text)
    return any(_keyword_hit(q, w) for aspect in aspects for w in ASPECT_KEYWORDS.get(aspect, ()))


def _surname(name: str) -> str:
    tokens = _norm(name).split()
    return tokens[-1] if tokens else ""


def mentions_other_professor(
    text: str, own_name: str, known_names, allowed_names: set[str] | None = None
) -> bool:
    """آیا متن نام استاد دیگری (غیر از صاحب ادعا و غیر از نام‌های پرسش) را می‌آورد؟

    ادعای «نمره تهرانیان از غلامیان بهتر بود» زیر پروفایل غلامیان، شاهد مثبتِ
    غلامیان نیست؛ چنین ردیفی در پرسش تک‌استادی سرو نمی‌شود. در پرسش مقایسه‌ای
    که هر دو نام آمده، هر دو طرف مجازند و ادعا نگه داشته می‌شود.
    """
    norm = _norm(text)
    allowed = allowed_names or set()
    own_tokens = set(_norm(own_name).split())
    for other in known_names:
        if other == own_name or other in allowed:
            continue
        surname = _surname(other)
        if len(surname) < 3 or surname in _NAME_PARTICLES or surname in own_tokens:
            continue
        if re.search(rf"(?<!\w){re.escape(surname)}(?:م|ت|ش|ها|های|ه|ی|و|رو|هم|ست)?(?!\w)", norm):
            return True
    return False


def is_questionish(text: str) -> bool:
    """ادعایی که در واقع پرسش است («امتحاناش چطور») شاهد محسوب نمی‌شود."""
    return bool(_QUESTIONISH_RE.search(_norm(text).strip()))


def is_stale(claim: dict, today: date | None = None) -> bool:
    """ادعای زمان‌حساس با تاریخ کهنه، در زمان سرو «قدیمی» است (بدون بازسازی فهرست)."""
    if claim.get("status") == "outdated":
        return True
    if claim.get("aspect") not in TIME_SENSITIVE:
        return False
    src_date = str((claim.get("source") or {}).get("date", ""))
    if not src_date:
        return False
    cutoff = ((today or date.today()) - timedelta(days=STALE_AFTER_DAYS)).isoformat()
    return src_date < cutoff


EVIDENCE_LABEL = {
    "direct": "تجربهٔ مستقیم",
    "form": "فرم استادشناسی",
    "hearsay": "شنیده",
    "other": "سایر",
}

ASPECT_LABEL = {
    "grading": "نمره‌دهی",
    "attendance": "حضور و غیاب",
    "teaching": "تدریس",
    "exam": "امتحان",
    "behavior": "اخلاق و رفتار",
    "resources": "منابع و جزوه",
    "schedule": "زمان کلاس",
    "availability": "ارائه‌ی درس",
}


def claim_line(claim: dict, label: str = "") -> str:
    src = claim.get("source") or {}
    date_ = src.get("date", "")
    mid = src.get("message_id", "?")
    conf = claim.get("confidence", 0)
    ev = EVIDENCE_LABEL.get(claim.get("evidence", ""), "")
    prefix = f"[{label}" if label else "["
    ev_part = f" | {ev}" if ev else ""
    return f"{prefix} {date_} | پیام #{mid}{ev_part} | اطمینان {conf:.2f}] {claim.get('claim', '')}"


def _usable(
    claim: dict, name: str, aspects: set[str], known_names, allowed: set[str], today
) -> bool:
    """فیلتر مشترک شاهد: جنبه‌ی مرتبط، بدون انتساب متقاطع، غیرپرسشی، غیرکهنه."""
    if aspects and claim.get("aspect") not in aspects:
        return False
    if is_stale(claim, today):
        return False
    text = str(claim.get("claim", ""))
    if is_questionish(text):
        return False
    if mentions_other_professor(text, name, known_names, allowed):
        return False
    return True


def build_claim_context(
    query: str, professor_names: list[str], max_chars: int = 2400, path: str | Path | None = None
) -> tuple[str, dict]:
    index = load(path)
    if not index or not professor_names:
        return "", {"claims": 0, "conflicts": 0, "sources": [], "relevant": 0, "aspects": []}

    aspects = wanted_aspects(query)
    known_names = set(index.get("profiles", {}).keys()) | set(professor_names)
    allowed = set(professor_names)
    today = date.today()
    blocks: list[str] = []
    stats = {"claims": 0, "conflicts": 0, "sources": [], "relevant": 0, "aspects": sorted(aspects)}

    for name in professor_names:
        profile = index.get("profiles", {}).get(name)
        if not profile:
            continue
        verified = profile.get("verified", [])
        conflicting = profile.get("conflicting", [])
        # هرگز بازگشت به ادعاهای بی‌ربط: پرسش جنبه‌دار فقط شاهد همان جنبه را می‌گیرد.
        selected = [c for c in verified if _usable(c, name, aspects, known_names, allowed, today)]
        relevant_conflicting = [
            c for c in conflicting if _usable(c, name, aspects, known_names, allowed, today)
        ]
        stats["relevant"] += len(selected) + len(relevant_conflicting)
        # تازه‌ترین شواهد اول: بودجه‌ی محدود نباید فقط به گزارش‌های قدیمی برسد.
        selected.sort(key=lambda c: str((c.get("source") or {}).get("date", "")), reverse=True)
        selected = selected[:4]
        lines = [f"«{name}» — ادعاهای مستند:"]
        for c in selected:
            lines.append("• " + claim_line(c))
            stats["claims"] += 1
            stats["sources"].append((c.get("source") or {}).get("message_id"))
        # تعارض را هرگز به‌صورت یک طرفه ارائه نکن؛ شمار واقعی هر طرف هم گفته می‌شود.
        conflict_shown = False
        for conflict in profile.get("conflicts", []):
            if aspects and conflict.get("aspect") not in aspects:
                continue
            pos_ids = conflict.get("positive", [])
            neg_ids = conflict.get("negative", [])
            pos = next((c for c in relevant_conflicting if c.get("claim_id") in pos_ids), None)
            neg = next((c for c in relevant_conflicting if c.get("claim_id") in neg_ids), None)
            if pos and neg:
                conflict_shown = True
                stats["conflicts"] += 1
                stats["sources"].append((pos.get("source") or {}).get("message_id"))
                stats["sources"].append((neg.get("source") or {}).get("message_id"))
                lines.append(
                    f"⚠️ تعارض در «{conflict['aspect']}» "
                    f"({len(pos_ids)} گزارش مثبت در برابر {len(neg_ids)} گزارش منفی): "
                    f"{claim_line(pos, 'مثبت')} در برابر {claim_line(neg, 'منفی')}"
                )
        if aspects and not selected and not conflict_shown:
            # نبودِ شاهدِ مرتبط صریح اعلام می‌شود؛ این جمله از داده مشتق شده، نه ادعای ساختگی.
            label = "، ".join(ASPECT_LABEL.get(a, a) for a in sorted(aspects))
            lines.append(f"• برای جنبه‌ی پرسیده‌شده ({label}) شاهد مستندی ثبت نشده است.")
            # فقط ادعاهای تأییدنشده/قدیمیِ همان جنبه، با برچسب روشن (نه جنبه‌ی بی‌ربط).
            labeled = [
                c
                for c in (profile.get("unverified", []) + profile.get("outdated", []))
                if c.get("aspect") in aspects
                and not is_questionish(str(c.get("claim", "")))
                and not mentions_other_professor(
                    str(c.get("claim", "")), name, known_names, allowed
                )
            ][:2]
            for c in labeled:
                # «کم‌اطمینان» نه «تأییدنشده»: اعتبارسنجی خودکار است، نه انسانی؛
                # برچسب باید سطح اطمینان را بگوید نه این‌که کسی آن را رد کرده باشد.
                label_c = "کم‌اطمینان" if c.get("status") == "unverified" else "قدیمی"
                lines.append("• " + claim_line(c, label_c))
        elif not aspects and not selected:
            # پرسش عمومی بدون هیچ شاهد تأییدشده: همان رفتار برچسب‌دار پیشین.
            fallback_claims = (profile.get("unverified", []) + profile.get("outdated", []))[:2]
            for c in fallback_claims:
                label_c = "کم‌اطمینان" if c.get("status") == "unverified" else "قدیمی"
                lines.append("• " + claim_line(c, label_c))
        blocks.append("\n".join(lines))

    result = "\n\n".join(blocks)[:max_chars].rstrip()
    return result, stats
