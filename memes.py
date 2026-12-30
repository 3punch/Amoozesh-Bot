"""فرستادن میم فارسیِ مرتبط پس از واکنش خنده‌دار روی پرسش استادها."""

from __future__ import annotations

import logging
import os
import random
import re
from dataclasses import dataclass

import requests

log = logging.getLogger("amoozeshbot")

# @persianmemebot یک ربات تلگرام است و API عمومی برای گرفتن میم ندارد؛ ربات‌های
# تلگرام هم نمی‌توانند پیام ربات دیگری را بخوانند. به‌جای آن میم‌های فارسیِ عمومی
# از ساب‌ردیت‌ها (پیش‌فرض: r/PersianMemes، r/Iranmemes و r/Iranian_memes) از طریق
# meme-api.com گرفته می‌شوند. عنوان و دسته‌ی پرسش برای انتخاب میمِ مرتبط و ساخت
# کپشن به کار می‌رود. منبع و ساب‌ردیت‌ها با متغیرهای محیطی قابل تغییرند.
MEMES_ENABLED = os.getenv("MEMES_ENABLED", "1") == "1"
MEME_API_URL = os.getenv("MEME_API_URL", "https://meme-api.com/gimme").rstrip("/")
MEME_SUBREDDITS = tuple(
    name.strip()
    for name in os.getenv("MEME_SUBREDDITS", "PersianMemes,Iranmemes,Iranian_memes").split(",")
    if name.strip()
)
MEME_LIMIT = int(os.getenv("MEME_LIMIT", "25") or 25)
MEME_TIMEOUT = float(os.getenv("MEME_TIMEOUT", "8") or 8)
MEME_MAX_BYTES = 5 * 1024 * 1024
FUNNY_REACTIONS = frozenset({"🤣", "😂"})

_HEADERS = {"User-Agent": "AmoozeshBot/2.0 (Persian meme fetcher)"}
_IMAGE_EXT_RE = re.compile(r"\.(?:jpe?g|png|gif|webp)(?:[?#].*)?$", re.IGNORECASE)

_RECENT: list[str] = []
_RECENT_MAX = 12

# دسته‌ی پرسش ⇒ کلیدواژه‌ها و کپشن میم. پرسش‌های استادها پیش‌فرض «میم استادها» می‌گیرند.
_TOPICS: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("امتحان", "میانترم", "میان ترم", "پایانترم", "پایان ترم", "کوییز", "تشریحی", "تست"),
        "😂 میم امتحان",
    ),
    (
        ("نمره", "معدل", "ارفاق", "مشروط", "افتادم", "افتادن"),
        "😂 میم نمره و معدل",
    ),
    (
        ("پروژه", "تمرین", "تحویل", "گزارش", "سمینار"),
        "😂 میم پروژه و تحویل",
    ),
    (
        ("حذف", "انتخاب واحد", "واحد", "درس", "کلاس", "ترم"),
        "😂 میم انتخاب واحد",
    ),
)
_DEFAULT_CAPTION = "😂 میم استادهای دانشگاه"
_STOPWORDS = frozenset(
    {
        "استاد",
        "دکتر",
        "چطوره",
        "چطور",
        "هست",
        "هستن",
        "است",
        "درباره",
        "دربارهی",
        "نظر",
        "بده",
        "بگو",
        "این",
        "اون",
        "برای",
        "با",
        "از",
        "که",
        "را",
        "یه",
        "یک",
        "خوب",
        "خوبه",
        "بد",
    }
)


@dataclass(frozen=True)
class Meme:
    """یک میم آماده‌ی ارسال: تصویر دانلودشده، آدرس منبع و کپشن مرتبط."""

    url: str
    caption: str
    image: bytes
    content_type: str


def _normalize(text: str) -> str:
    return text.replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ").lower()


def _tokens(text: str) -> list[str]:
    return re.findall(r"\w+", text)


def _topic_keywords(normalized: str) -> tuple[str, ...]:
    for keywords, _caption in _TOPICS:
        if any(keyword in normalized for keyword in keywords):
            return keywords
    return ()


def _caption(query: str, normalized: str) -> str:
    for keywords, caption in _TOPICS:
        if any(keyword in normalized for keyword in keywords):
            title = caption
            break
    else:
        title = _DEFAULT_CAPTION
    short = " ".join(query.split())
    if len(short) > 80:
        short = short[:77].rstrip() + "…"
    return f"{title}\n«{short}»"


def _payload_items(payload: object) -> list[tuple[str, str]]:
    """آیتم‌های معتبر تصویری را از پاسخ meme-api جدا می‌کند."""
    if not isinstance(payload, dict):
        return []
    items = payload.get("memes")
    if not isinstance(items, list):
        items = [payload]
    found: list[tuple[str, str]] = []
    for item in items:
        if not isinstance(item, dict) or item.get("nsfw") or item.get("spoiler"):
            continue
        url = item.get("url")
        if not isinstance(url, str) or not _IMAGE_EXT_RE.search(url):
            continue
        title = item.get("title") if isinstance(item.get("title"), str) else ""
        found.append((url, title))
    return found


def _candidates() -> list[tuple[str, str]]:
    """میم‌های فارسی را از ساب‌ردیت‌های تنظیم‌شده جمع می‌کند."""
    seen: set[str] = set()
    found: list[tuple[str, str]] = []
    for subreddit in MEME_SUBREDDITS:
        url = f"{MEME_API_URL}/{subreddit}/{MEME_LIMIT}"
        try:
            response = requests.get(url, headers=_HEADERS, timeout=MEME_TIMEOUT)
            response.raise_for_status()
            payload = response.json()
        except Exception as exc:
            log.debug("دریافت فهرست میم از r/%s ناموفق بود: %s", subreddit, exc)
            continue
        for meme_url, title in _payload_items(payload):
            if meme_url in seen:
                continue
            seen.add(meme_url)
            found.append((meme_url, title))
    return found


def _rank(query: str, candidates: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """میم‌های هم‌موضوع با پرسش را اول می‌آورد و میم‌های تکراری اخیر را عقب می‌راند."""
    normalized = _normalize(query)
    topic = _topic_keywords(normalized)
    query_tokens = {
        token for token in _tokens(normalized) if len(token) >= 3 and token not in _STOPWORDS
    }

    def score(item: tuple[str, str]) -> int:
        _url, title = item
        normalized_title = _normalize(title)
        points = sum(2 for keyword in topic if keyword in normalized_title)
        points += sum(1 for token in query_tokens if token in normalized_title)
        return points

    scored = [(score(item), item) for item in candidates]
    random.shuffle(scored)
    scored.sort(key=lambda pair: pair[0], reverse=True)
    ordered = [item for _points, item in scored]
    fresh = [item for item in ordered if item[0] not in _RECENT]
    return fresh or ordered


def _sniff_type(content: bytes) -> str:
    if content.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if content.startswith(b"\x89PNG"):
        return "image/png"
    if content.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "image/webp"
    return ""


def _download(url: str) -> tuple[bytes, str]:
    response = requests.get(url, headers=_HEADERS, timeout=MEME_TIMEOUT)
    response.raise_for_status()
    content = response.content
    if not content or len(content) > MEME_MAX_BYTES:
        raise ValueError("حجم تصویر نامعتبر است")
    content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
    if not content_type.startswith("image/"):
        content_type = _sniff_type(content)
    if not content_type:
        raise ValueError("نوع محتوای تصویر نامعتبر است")
    return content, content_type


def meme_for_query(query: str, emoji: str | None) -> Meme | None:
    """برای واکنش خنده‌دار، یک میم فارسیِ مرتبط با پرسش برمی‌گرداند؛ وگرنه None."""
    if not MEMES_ENABLED or emoji not in FUNNY_REACTIONS:
        return None
    candidates = _candidates()
    if not candidates:
        log.debug("میم فارسی پیدا نشد؛ پرسش بدون میم پاسخ داده می‌شود.")
        return None
    normalized = _normalize(query)
    caption = _caption(query, normalized)
    for url, _title in _rank(query, candidates)[:3]:
        try:
            image, content_type = _download(url)
        except Exception as exc:
            log.debug("دریافت تصویر میم %s ناموفق بود: %s", url, exc)
            continue
        _RECENT.append(url)
        del _RECENT[:-_RECENT_MAX]
        return Meme(url=url, caption=caption, image=image, content_type=content_type)
    return None
