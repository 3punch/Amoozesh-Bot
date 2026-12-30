"""ناشناس‌سازی اطلاعات شخصی دانشجویان پیش از هر پردازش/ارسال به مدل.

هدف: حذف نام و شناسهٔ دانشجو، شماره تلفن، ایمیل، شماره دانشجویی و لینک‌های
خصوصی، در حالی که شناسهٔ پیام و تاریخ (برای استناد) و نام استادها حفظ شوند.
"""

from __future__ import annotations

import hashlib
import re

# منابع رسمی استادشناسی، جزء اطلاعات شخصی نیستند و برای استناد لازم‌اند
OFFICIAL_HANDLES = {"@tahqiqat_bot", "@unni_news", "@ostad_tnb", "@TH_Shomal_Bot"}

MENTION_RE = re.compile(r"@[A-Za-z0-9_]{3,}")
PHONE_RE = re.compile(r"(?:\+?98|0)\s*9\d{2}[\s\-]?\d{3}[\s\-]?\d{4}")
EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
NATIONAL_ID_RE = re.compile(r"(?<!\d)\d{10}(?!\d)")
STUDENT_ID_RE = re.compile(r"(?<!\d)(?:4\d{7}|[89]\d{7,9})(?!\d)")
PRIVATE_LINK_RE = re.compile(r"https?://t\.me/\+[A-Za-z0-9_\-]+|t\.me/\+[A-Za-z0-9_\-]+")
URL_RE = re.compile(r"https?://\S+|www\.\S+")


def pseudonym(identifier: str) -> str:
    """شناسهٔ پایدار و یک‌طرفه برای یک کاربر؛ بدون ذخیرهٔ نام اصلی."""
    digest = hashlib.sha256(identifier.encode("utf-8")).hexdigest()[:8]
    return f"user_{digest}"


def anonymize_text(text: str) -> str:
    if not text:
        return ""
    t = str(text)
    # ایمیل را قبل از @handleها حذف کن تا بخشی از آن به‌عنوان منشن باقی نماند
    t = EMAIL_RE.sub("[ایمیل_حذف‌شده]", t)
    t = MENTION_RE.sub(
        lambda m: m.group(0) if m.group(0).lower() in {h.lower() for h in OFFICIAL_HANDLES} else "[منشن_حذف‌شده]",
        t,
    )
    t = PHONE_RE.sub("[شماره_حذف‌شده]", t)
    t = NATIONAL_ID_RE.sub("[کد_حذف‌شده]", t)
    t = STUDENT_ID_RE.sub("[شماره_دانشجویی_حذف‌شده]", t)
    t = PRIVATE_LINK_RE.sub("[لینک_خصوصی_حذف‌شده]", t)
    t = URL_RE.sub("[لینک_حذف‌شده]", t)
    return re.sub(r"[ \t]{2,}", " ", t).strip()


def anonymize_sender(name: str, sender_id: str) -> str:
    return pseudonym(sender_id or name or "unknown")


def has_pii(text: str) -> bool:
    """برای تست: آیا هنوز هیچ الگوی شخصی در متن باقی مانده؟"""
    official = {h.lower() for h in OFFICIAL_HANDLES}
    mentions = [
        m.group(0)
        for m in re.finditer(r"(?<!\[)@[A-Za-z0-9_]{3,}", text)
        if m.group(0).lower() not in official
    ]
    return bool(
        EMAIL_RE.search(text)
        or PHONE_RE.search(text)
        or NATIONAL_ID_RE.search(text)
        or PRIVATE_LINK_RE.search(text)
        or mentions
    )
