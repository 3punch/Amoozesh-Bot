"""واکنش کوتاه و مبتنی بر داده به پرسش‌های مربوط به استادها."""

from __future__ import annotations

import re

import deep
import fallback

# خنده فقط وقتی آرشیو برای همان استاد نشانه‌ی واقعی شوخی/خنده دارد؛ منفی‌بودن
# نظرها به‌تنهایی دلیل تمسخر نیست.
HUMOR_RE = re.compile(r"[😂🤣😅😆]|شوخی|طنز|خنده(?:دار|‌دار|‌ای)?")


def reaction_for_query(store, query: str, facts: str | None) -> str | None:
    """برای پرسش مستند درباره‌ی استاد، یک واکنش متناسب برمی‌گرداند.

    نظرهای آرشیو صرفاً بازخورد دانشجویان‌اند، نه حکم قطعی درباره‌ی شخص استاد.
    اگر پرسش استاد را مشخص نکند، واکنشی نمی‌زنیم.
    """
    if not facts:
        return None

    names = deep._names_in_query(store, query)
    if not names:
        return None

    keys = fallback._name_keys(store)
    positive = negative = 0
    has_archive_humor = False

    for name in names:
        profile = fallback.professor_profile(store, name)
        if not profile:
            continue
        positive += profile["positive"]
        negative += profile["negative"]

        professor = next((p for p in store.professors if p.name == name), None)
        if professor is None:
            continue
        for comment in professor.comments:
            if fallback._is_question(comment):
                continue
            # در پیام‌های چنداستادی، شوخی باید به خود همین استاد منتسب شده باشد.
            if not fallback._attributed(comment, keys, name).get(name, 0):
                continue
            if HUMOR_RE.search(comment):
                has_archive_humor = True
                break

    if has_archive_humor:
        return "🤣"
    if positive + negative < 2:
        # داده‌ی کافی برای قضاوت نیست، ولی پرسش درباره‌ی استاد بود و پاسخ داده شد؛
        # یک واکنش خنثی (تأیید دریافت/پاسخ) بهتر از سکوت کامل است.
        return "👍"
    if negative > positive:
        return "😐"
    if positive > negative:
        return "👍"
    return "🤔"
