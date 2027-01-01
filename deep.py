"""
حالت «تحلیل مدل» (deep) — وقتی مدل واقعاً متن را می‌خواند و خودش نتیجه می‌گیرد.

حالت پیش‌فرض ربات «سریع» است: پاسخ از داده ساخته می‌شود (fallback.py) و زیر یک
ثانیه برمی‌گردد. این ماژول مسیر دوم را می‌سازد که کاربر با دکمه‌ی «🔓 تحلیل بدون سانسور»
یا دستور `/deep` انتخاب می‌کند.

تفاوت اصلی با حالت سریع:
    • به مدل **متن کامل** شناسنامه‌ی استادها داده می‌شود، نه زمینه‌ی ۴۰۰۰ کاراکتری.
    • پرامپت از مدل «فهم» می‌خواهد: کنایه، شوخی، جمله‌ی مشترک دو استاد، لحن کلی.
    • خروجی هنوز اعتبارسنجی می‌شود: ساعت/سال/امتیاز ساختگی رد می‌شود.

علاوه بر متن خام، یک «خلاصه‌ی عددی» هم به مدل می‌دهیم؛ هم به فهمش کمک می‌کند و
هم باعث می‌شود اعدادی که در پاسخ می‌نویسد قابل ردیابی باشند.

متغیرهای محیطی:
    DEEP_CONTEXT_CHARS  سقف متن زمینه‌ی حالت مدل            (پیش‌فرض: 14000)
    DEEP_MAX_TOKENS     حداکثر توکن پاسخ مدل                (پیش‌فرض: 500)
    DEEP_NUM_CTX        اندازه‌ی پنجره‌ی زمینه‌ی حالت مدل    (پیش‌فرض: 8192)
    DEEP_TIMEOUT        مهلت هر درخواست به ثانیه             (پیش‌فرض: 900)
"""

from __future__ import annotations

import os
import re
import time

import api_llm
import distilled
import fallback
import llm
from prompts import ABSTENTION_LINE, ABSTENTION_MARKERS, build_analysis_messages
from retrieval import normalize, prioritize_comments

DEEP_CONTEXT_CHARS = int(os.getenv("DEEP_CONTEXT_CHARS", "14000"))
DEEP_MAX_TOKENS = int(os.getenv("DEEP_MAX_TOKENS", "500"))
DEEP_NUM_CTX = int(os.getenv("DEEP_NUM_CTX", "8192"))
DEEP_TIMEOUT = int(os.getenv("DEEP_TIMEOUT", "900"))
# در حالت تحلیل بدون سانسور، درخواست عمیق فقط به مدل محلی می‌رود؛ اگر مدل حاضر
# نباشد، بی‌صدا به سرویس ابریِ دارای سیاست‌های متفاوت سوییچ نکن.
UNCENSORED_LOCAL_ONLY = os.getenv("UNCENSORED_LOCAL_ONLY", "1") == "1"
MAX_PROFESSORS = 3
# چند جمله‌ی «شواهد کلیدی» برای هر استاد (خلاصه‌ی ماشینی، پیش از متن خام)
MAX_EVIDENCE = 8
EVIDENCE_CHARS = 260
# سهم محافظت‌شده‌ی متن خام نظرها از بودجه‌ی DEEP_CONTEXT_CHARS. بدون این سهم،
# بخش‌های ساختاریافته کل بودجه را می‌گرفتند و متن نظرها وسط جمله بریده می‌شد.
RAW_COMMENT_MIN_SHARE = float(os.getenv("DEEP_RAW_COMMENT_SHARE", "0.4") or 0.4)
# چند نظر بلند/پرجزئیات در هر حالت به‌طور تضمینی وارد زمینه شوند.
GUARANTEED_DETAILED_COMMENTS = int(os.getenv("DEEP_DETAILED_COMMENTS", "3") or 3)
# یادداشت شفاف درباره‌ی نظرهایی که در بودجه‌ی زمینه جا نشدند (بدون بریدن وسط جمله).
NOTE_OMITTED_SAMPLE = "(برای بودجه‌ی زمینه، {omitted} نظر دیگر کامل نیامد.)"
RAW_COMMENTS_TITLE = "متن نظرات دانشجویان (آرشیو بدون تاریخ؛ ممکن است قدیمی باشد)"
# لایهٔ ادعاهای مستند (RAG): با جایگزینی knowledge_index.json بدون آموزش مجدد به‌روز می‌شود.
CLAIM_RAG = os.getenv("CLAIM_RAG", "1") == "1"
CLAIM_RAG_CHARS = int(os.getenv("CLAIM_RAG_CHARS", "1600"))

# ---------------------------------------------------------------- ساخت زمینه


# اجزای نام که به‌تنهایی نام‌شناس نیستند («صفایی زاده»، «قلی پور»).
NAME_PARTICLES = {"زاده", "پور", "خان", "آقا", "سید", "میر", "مال", "کهنه", "قزل"}


def _token_positions(haystack: list[str]) -> dict[str, list[int]]:
    """واژه → فهرست جایگاه‌ها؛ تطبیق واژه‌به‌واژه، نه زیررشته‌ای."""
    positions: dict[str, list[int]] = {}
    for index, token in enumerate(haystack):
        positions.setdefault(token, []).append(index)
    return positions


def _find_sequence(query_tokens: list[str], needle: list[str], occupied: set[int]) -> int:
    """جایگاه اولین دنباله‌ی کامل و آزاد از واژه‌ها؛ -۱ اگر نبود."""
    if not needle:
        return -1
    width = len(needle)
    for start in range(len(query_tokens) - width + 1):
        if start in occupied:
            continue
        if query_tokens[start : start + width] == needle:
            return start
    return -1


def _known_professor_names(store) -> list[str]:
    """نام همه‌ی استادانِ قابل‌شناسایی: شناسنامه‌های professors.txt + پروفایل‌های ایندکس ادعا.

    ایندکس (knowledge_index.json) ممکن است استادهایی داشته باشد که در professors.txt
    نیستند؛ بدون این یکسان‌سازی، پرسش درباره‌ی آن‌ها «بی‌نام» می‌ماند و به مسیر
    ضعیفِ مدل می‌رود. فقط نام‌های تازه اضافه می‌شوند تا شمارش مالکیت نام‌خانوادگی
    و رفتار شناسایی پیشین دست‌نخورده بماند.
    """
    names = [p.name for p in store.professors]
    seen = set(names)
    try:
        from knowledge import rag

        profiles = rag.load().get("profiles", {})
        for name in profiles:
            if name and name not in seen:
                seen.add(name)
                names.append(name)
    except ImportError:
        pass
    return names


def _names_in_query(store, query: str) -> list[str]:
    """استادهایی که نامشان در پرسش آمده، به همان ترتیبی که پرسیده شده.

    تطبیق واژه‌به‌واژه است تا «پور» داخل «پورکریمی» به «قلی پور» و پسوند
    «زاده» به «صفایی زاده» نچسبد. هر واژه فقط یک‌بار به یک استاد نسبت داده
    می‌شود؛ برای همین در «حسین زاده لطفی» واژه‌های مصرف‌شده از دسترس سایر
    استادها بیرون می‌مانند.
    """
    query_tokens = normalize(query).split()
    if not query_tokens:
        return []

    # تعداد مالکیت هر نام‌خانوادگی؛ برای جدا کردن نام‌شناس از نام مشترک.
    # نام‌ها از اجتماع شناسنامه‌ها و ایندکس ادعا می‌آیند تا استادانِ فقط-ایندکس هم
    # شناسایی شوند (پوشش کامل ایندکس، نه فقط professors.txt).
    names = _known_professor_names(store)
    owners: dict[str, int] = {}
    for prof_name in names:
        tokens = normalize(prof_name).split()
        if tokens:
            owners[tokens[-1]] = owners.get(tokens[-1], 0) + 1

    found: list[tuple[int, str]] = []
    occupied: set[int] = set()
    for prof_name in names:
        tokens = normalize(prof_name).split()
        if not tokens:
            continue
        surname = tokens[-1]

        position, width = -1, 0
        # ۱) دقیق‌ترین: نام کامل، سپس بخش پایانی چندواژه‌ای.
        for size in (min(4, len(tokens)), min(3, len(tokens)), 2):
            if size < 2:
                continue
            candidate = tokens[-size:]
            # دنباله‌ای که فقط از اجزای عمومی ساخته شده نام‌شناس نیست.
            if all(part in NAME_PARTICLES for part in candidate):
                continue
            position = _find_sequence(query_tokens, candidate, occupied)
            if position >= 0:
                width = size
                break
        # ۲) نام‌خانوادگی یکتا، تنها وقتی نام کامل پیدا نشد.
        if position < 0 and len(surname) >= 3 and surname not in NAME_PARTICLES:
            unique = owners.get(surname, 0) == 1
            exact = _find_sequence(query_tokens, [surname], occupied)
            if exact >= 0 and unique:
                position, width = exact, 1
            elif exact < 0 and unique and len(surname) >= 4:
                # تحمل غلط محاوره‌ای: «رحیمه» برای «رحیم» (فقط واژه‌ی کامل).
                alias = _find_sequence(query_tokens, [surname + "ه"], occupied)
                if alias >= 0:
                    position, width = alias, 1

        if position >= 0:
            # واژه‌های نام را مصرف‌شده علامت بزن تا استاد دیگری آن‌ها را نگیرد.
            occupied.update(range(position, min(position + width, len(query_tokens))))
            found.append((position, prof_name))

    found.sort()
    return [name for _, name in found][:MAX_PROFESSORS]


# ---------------------------------------------------------------- روشن‌سازی و خودداری

# اشاره‌ی ضمیر به استادِ قبلی («ایشون»، «غیابش»، «این استاد») بدون نام صریح.
_ANAPHORA_RE = re.compile(
    r"(?:ایشون|ایشان|اون استاد|این استاد|همون استاد|اون دکتر|این دکتر)"
    r"|(?:نمره|امتحان|حضور|غیاب|تدریس|کلاس|اخلاق|رفتار|جزوه|سوال|درس)\s?ش(?:\s|$|و|ه|ون)"
)
FOLLOWUP_TTL_SECONDS = 600  # مرجع گفتگو فقط ۱۰ دقیقه معتبر است


def followup_reference(
    store, query: str, last_name: str | None, last_ts: float | None, now: float | None = None
) -> str | None:
    """استادِ آخرین پرسشِ همین گفتگو، وقتی پرسش جدید فقط ضمیر دارد.

    هسته‌ی مشترک تلگرام/بله: اگر پرسش نام صریح دارد یا اشاره‌ی ضمیر ندارد،
    یا مرجع کهنه است، None برمی‌گردد (رفتار قبلی دست‌نخورده می‌ماند).
    """
    if not last_name or last_ts is None:
        return None
    if (time.time() if now is None else now) - last_ts > FOLLOWUP_TTL_SECONDS:
        return None
    if _names_in_query(store, query):
        return None
    if not _ANAPHORA_RE.search(normalize(query)):
        return None
    return last_name


# لقب + نامِ ناشناخته: پرسش درباره‌ی استادی که در آرشیو نیست نباید با شواهد ضعیف
# («نزدیک‌ترین شناسنامه») به مدل برسد؛ باید روشن‌سازی/خودداری قطعی شود.
_HONORIFIC_RE = re.compile(r"(?:استاد|دکتر|اقای|خانم|مهندس)\s+([^\s،.؟?!]+)")
# واژه‌هایی که پس از لقب می‌آیند ولی نام شخص نیستند (پرسش عمومی درباره‌ی استادها).
_GENERIC_AFTER_HONORIFIC = frozenset(
    {
        "خوب",
        "بد",
        "بهترین",
        "خوبه",
        "خوبی",
        "بدی",
        "چطوره",
        "چطور",
        "چیه",
        "کیه",
        "کی",
        "کدوم",
        "کدام",
        "ها",
        "های",
        "و",
        "یا",
        "این",
        "اون",
        "همون",
        "هر",
        "همه",
        "درس",
        "است",
        "هست",
        "هستن",
        "هستند",
        "باشه",
        "کیان",
        "چیان",
        "داریم",
        "دارن",
        "دارند",
        "گرفتم",
        "بگیرم",
        "پیشنهاد",
        "معرفی",
        # حروف اضافه/واژه‌های ربط که پس از لقب می‌آیند ولی نام شخص نیستند
        # («استاد برای ریاضی…»، «استاد از کجا…»)؛ نام شخصی واقعی توکن جداست.
        "برای",
        "از",
        "به",
        "با",
        "که",
        "را",
        "رو",
        "هم",
        "مثل",
        "درباره",
        "راجع",
        "سراغ",
        "تو",
        "توی",
        "چی",
        "چه",
        "کجا",
        "داری",
        "داره",
        "هستش",
        "میشناسی",
        "می‌شناسی",
    }
)

# پرسش عمومیِ «بهترین استاد / استادهای این ترم» بدون نام مشخص: انتخاب خودسرانه‌ی
# یک استاد ممنوع است؛ باید روشن‌سازی امن یا اعلام نبودِ شواهد مقایسه‌ای شود.
_GENERIC_PROFESSOR_RE = re.compile(
    r"(?:بهترین|خوبترین|کدوم|کدام|چه)\s+(?:استاد|استادها|استادا|دکتر|اساتید)"
    r"|(?:استادهای|استادای|استادها|استاد\s+های|اساتید|استاد)\s+(?:این\s+ترم\s+)?(?:کیا|کیان|کیه|کین|چی|چیا|لیست|فهرست)"
    r"|(?:استاد|دکتر)\s+(?:خوب|خوبی|بهتر|مناسب|پیشنهادی)\s+(?:کیه|کی|چیه|سراغ|داری|پیشنهاد|معرفی|میشناسی|می‌شناسی)"
    r"|(?:لیست|فهرست)\s+(?:استاد|استادها|اساتید)"
    r"|\b(?:best|which|who)\b[\w\s]{0,40}\bprofessor\b"
    r"|\bprofessor\b[\w\s]{0,40}\bbest\b"
)


def _unresolved_professor_token(store, query: str) -> str | None:
    """نام شخصی پس از لقب که در آرشیو (شناسنامه یا ایندکس) ثبت نشده است.

    اگر پرسش درباره‌ی درس باشد (واژه، نامِ درس است) یا پرسش عمومی باشد (واژه‌ی
    عمومی پس از لقب)، None؛ وگرنه نامِ ناشناخته تا به‌جای تحلیل ضعیف،
    روشن‌سازی/خودداری صادقانه شود.
    """
    match = _HONORIFIC_RE.search(normalize(query))
    if not match:
        return None
    token = match.group(1)
    if len(token) < 3 or token in _GENERIC_AFTER_HONORIFIC:
        return None
    if store.courses is not None:
        for raw in store.courses.get("نام درس", []):
            if token in normalize(str(raw)).split():
                return None
    return token


def _clarification(store, query: str) -> str | None:
    """پرسش مبهم (نام مشترک، ضمیر بی‌مرجع، استاد ناشناخته یا پرسش عمومیِ
    «بهترین استاد») ⇒ سوال روشن‌سازی، نه حدس و نه انتخاب خودسرانه‌ی استاد."""
    if _names_in_query(store, query):
        return None
    kws = store.keywords(query)
    ambiguous, tokens = store.ambiguous_names(kws)
    if ambiguous:
        return fallback.ambiguous_name_answer(ambiguous, tokens)
    if _ANAPHORA_RE.search(normalize(query)):
        return (
            "❓ درباره‌ی کدام استاد یا درس می‌پرسی؟\n"
            "نام استاد (یا درس) را هم بنویس تا از تجربه‌های ثبت‌شده جواب بدهم؛ "
            "بدون نام، ممکن است درباره‌ی شخص اشتباهی جواب بدهم."
        )
    # پرسش عمومیِ «بهترین استاد کیه؟ / استادهای این ترم کیا هستند؟» بدون نام
    # مشخص و بدون لنگر درس: به‌جای انتخاب یک استادِ بی‌ربط، روشن‌سازی امن.
    if _GENERIC_PROFESSOR_RE.search(normalize(query)) and not store.match_courses(kws):
        return (
            "❓ درباره‌ی کدام استاد یا درس می‌پرسی؟\n"
            "بدون نام مشخص، شواهد مقایسه‌ای کافی نیست و نمی‌توانم استادی را «بهترین» معرفی کنم.\n"
            "• برای مقایسه، نام دو یا چند استاد را بنویس (مثلاً «الف یا ب برای درس ایکس؟»).\n"
            "• برای ارائه‌های این ترم، نام درس را بنویس تا استادان همان درس را از جدول رسمی بگویم."
        )
    unknown = _unresolved_professor_token(store, query)
    if unknown:
        return (
            f"❓ استاد «{unknown}» در آرشیو این ترم ثبت نشده است.\n"
            "نام کامل یا نام خانوادگی استاد را دقیق بنویس؛ اگر درباره‌ی استاد دیگری می‌پرسی، "
            "نامش را بگو تا از تجربه‌های ثبت‌شده جواب بدهم."
        )
    return None


def _aspect_evidence_exists(store, names: list[str], aspects: set[str]) -> bool:
    """آیا برای جنبه‌ی پرسیده‌شده دست‌کم یک شاهد مرتبط وجود دارد؟

    دو لایه بررسی می‌شود: ادعاهای مستندِ تازه‌ی همان جنبه، و نظرهای خامِ
    منتسب به همین استاد که واژه‌ی همان جنبه را دارند. اگر هیچ‌کدام نبود،
    پاسخ صادقانه‌ی «اطلاعات مطمئن ندارم» درست است، نه تحلیل شاهد بی‌ربط.
    """
    try:
        from knowledge import rag
    except ImportError:
        return True  # بدون لایه‌ی ادعا، قضاوت جنبه‌ای ممکن نیست؛ مسیر قبلی ادامه می‌یابد

    index = rag.load()
    profiles = index.get("profiles", {}) if isinstance(index, dict) else {}
    known = set(profiles.keys()) | set(names) | {p.name for p in store.professors}
    allowed = set(names)
    for name in names:
        profile = profiles.get(name) or {}
        for claim in profile.get("verified", []) + profile.get("conflicting", []):
            if claim.get("aspect") not in aspects:
                continue
            text = str(claim.get("claim", ""))
            if rag.is_stale(claim) or rag.is_questionish(text):
                continue
            if rag.mentions_other_professor(text, name, known, allowed):
                continue
            return True

    for name in names:
        professor = next((p for p in store.professors if p.name == name), None)
        if professor is None:
            continue
        for comment in professor.comments:
            if fallback._is_question(comment):
                continue
            if not rag.matches_aspects(comment, aspects):
                continue
            if rag.mentions_other_professor(comment, name, known, allowed):
                continue
            return True
    return False


def _abstention_text(names: list[str], aspects: set[str]) -> str:
    """پیام خودداری صادقانه؛ فقط از وضعیت واقعی آرشیو مشتق می‌شود."""
    try:
        from knowledge.rag import ASPECT_LABEL
    except ImportError:
        ASPECT_LABEL = {}
    label = " و ".join(ASPECT_LABEL.get(a, a) for a in sorted(aspects))
    who = "، ".join(f"«{n}»" for n in names)
    return (
        f"{ABSTENTION_LINE}\n"
        f"• درباره‌ی {label} {who} گزارش مستندی در آرشیو ثبت نشده است.\n"
        "• اگر نام درس یا ترم را هم بگویی، دقیق‌تر جست‌وجو می‌کنم."
    )


def _professor_block(store, name: str) -> tuple[str, str]:
    """(خلاصه‌ی عددی، متن کامل نظرات) برای یک استاد."""
    professor = next((p for p in store.professors if p.name == name), None)
    if professor is None:
        return "", ""

    profile = fallback.professor_profile(store, name) or {}
    digest = [
        f"«{professor.name}»",
        f"  پیام‌های آرشیو: {profile.get('comments', 0)}",
        f"  نظر مثبت: {profile.get('positive', 0)} · نظر منفی: {profile.get('negative', 0)}",
    ]
    scores = profile.get("scores") or {}
    if scores:
        average = sum(scores.values()) / len(scores)
        digest.append(f"  میانگین فرم استادشناسی: {average:.1f} از 10")
        digest.append("  امتیازهای فرم: " + " · ".join(f"{k} {v}" for k, v in scores.items()))
    if profile.get("strengths"):
        digest.append("  نکات مثبت استخراج‌شده: " + "؛ ".join(profile["strengths"]))
    if profile.get("warnings"):
        digest.append("  هشدارهای استخراج‌شده: " + "؛ ".join(profile["warnings"]))

    comments = prioritize_comments(professor.comments) or [professor.body]
    body = "\n".join(f"- {c}" for c in comments if c.strip())
    return "\n".join(digest), body


def _evidence(store, name: str, aspects: set[str] | None = None) -> list[str]:
    """مهم‌ترین جمله‌های یک استاد، پیش از ریختن متن خام جلوی مدل.

    مدل‌های کوچک در متن بلند گم می‌شوند؛ اگر شواهد پررنگ را جدا و اول بدهیم،
    کیفیت قضاوتشان بالا می‌رود و توکن کمتری هم مصرف می‌شود.
    پرسش جنبه‌دار فقط شواهد همان جنبه را می‌گیرد؛ شاهد جنبه‌ی دیگر (مثلاً
    حضور و غیاب برای پرسش امتحان) جایگزین نمی‌شود.
    """
    professor = next((p for p in store.professors if p.name == name), None)
    if professor is None:
        return []
    matcher = None
    if aspects:
        try:
            from knowledge.rag import matches_aspects

            matcher = matches_aspects
        except ImportError:
            matcher = None
    keys = fallback._name_keys(store)
    scored: list[tuple[int, int, str]] = []
    for comment in professor.comments:
        if fallback._is_question(comment):
            continue
        if matcher is not None and not matcher(comment, aspects):
            continue
        # فقط بخشی از پیام که درباره‌ی همین استاد است حساب می‌شود
        owned = fallback._attributed(comment, keys, name).get(name, 0)
        if not owned:
            continue
        clean = " ".join(comment.split())[:EVIDENCE_CHARS].rstrip()
        if len(clean) < 12:
            continue
        scored.append((abs(owned), owned, clean))
    scored.sort(key=lambda item: item[0], reverse=True)

    seen: set[str] = set()
    picked: list[str] = []
    for _, score, text in scored:
        key = text[:40]
        if key in seen:
            continue
        seen.add(key)
        sign = "مثبت" if score > 0 else "منفی"
        picked.append(f"- [{sign}] {text}")
        if len(picked) >= MAX_EVIDENCE:
            break
    return picked


def _comment_candidates(professor) -> list[str]:
    """ترتیب ورود نظرها به زمینه: پرجزئیات‌ترین‌ها اول، بعد نظرهای دارای ارزیابی.

    حالت «تحلیل مدل» وعده می‌دهد متن واقعی نظرها را بدهد، نه بریده‌ی ۹۰۰
    کاراکتری پاسخ سریع. اگر بودجه کم باشد و فقط ترتیب اولویت را دنبال کنیم،
    ممکن است تجربه‌های بلند و پرجزئیات (که بیشترین اطلاعات را دارند) بیرون
    بمانند؛ پس چند نظر بلند از ابتدا تضمین می‌شوند.
    """
    comments = [
        comment
        for comment in (prioritize_comments(professor.comments) or [professor.body])
        if comment.strip()
    ]
    detailed = sorted(comments, key=len, reverse=True)[:GUARANTEED_DETAILED_COMMENTS]
    ordered: list[str] = []
    seen: set[str] = set()
    for comment in detailed + comments:
        key = comment.strip()
        if key in seen:
            continue
        seen.add(key)
        ordered.append(comment)
    return ordered


def _raw_comment_section(
    comment_lists: list[tuple[str, list[str]]], budget: int
) -> tuple[str, dict]:
    """متن نظرها در حد بودجه: هر نظر کامل می‌آید یا اصلاً نمی‌آید.

    بریدن وسط جمله (رفتار قبلی) بدترین حالت است: مدل نیمی از قضاوت دانشجو را
    می‌خواند و ممکن است نتیجه‌ی برعکس بگیرد. این‌جا نظرها یکی‌یکی و کامل اضافه
    می‌شوند و تعداد نظرهای جا نشده صریح اعلام می‌شود.
    """
    chosen: dict[str, list[str]] = {name: [] for name, _ in comment_lists}
    total = sum(len(comments) for _, comments in comment_lists)
    included = 0
    used = 0
    note_reserve = len(NOTE_OMITTED_SAMPLE) + 12  # جای «N نظر» و فاصله‌ها
    depth = max((len(comments) for _, comments in comment_lists), default=0)
    # نوبتی بین استادها می‌چرخیم تا بودجه‌ی کم فقط سهم استاد اول نشود.
    for position in range(depth):
        for name, comments in comment_lists:
            if position >= len(comments):
                continue
            comment = comments[position]
            cost = len(comment) + 3  # «- » و خط جدید
            if not chosen[name]:
                # سرصفحه‌ی «### نام» و جداکننده‌ی بین بلوک‌ها
                cost += len(name) + 5 + (2 if included else 0)
            if used + cost + note_reserve > budget:
                continue  # این نظر بلند جا نشد؛ نظرهای کوتاه‌تر بعدی امتحان می‌شوند
            chosen[name].append(comment)
            used += cost
            included += 1

    blocks = [
        f"### {name}\n" + "\n".join(f"- {comment}" for comment in comments)
        for name, comments in chosen.items()
        if comments
    ]
    text = "\n\n".join(blocks)
    omitted = total - included
    if omitted > 0:
        text += "\n\n" + NOTE_OMITTED_SAMPLE.format(omitted=omitted)
    return text, {"included": included, "total": total, "omitted": omitted}


def _fit_sections(sections: list[tuple[int, int, str, str]], budget: int) -> tuple[list, int]:
    """بخش‌های ساختاریافته را به ترتیب اولویت جا می‌دهد؛ هیچ بخشی نصفه نمی‌آید.

    sections: (اولویت حذف، ترتیب نمایش، عنوان، متن) — اولویت کمتر یعنی مهم‌تر.
    برگشت: بخش‌های انتخاب‌شده به ترتیب نمایش، و مجموع کاراکتر مصرف‌شده.
    """
    kept: list[tuple[int, int, str, str]] = []
    used = 0
    for priority, order, title, body in sorted(sections, key=lambda item: (item[0], item[1])):
        body = body.strip()
        if not body:
            continue
        # طول واقعی پس از رندر: «## » + عنوان + خط جدید + متن، و دو خط جداکننده.
        cost = len(title) + len(body) + 5 + (2 if kept else 0)
        if used + cost > budget:
            if kept:
                continue
            # حتی اولین بخش جا نمی‌شود: به‌جای سرریز، همان بخش را با نشانه‌ی
            # بریدگی کوتاه می‌کنیم (داده‌ی ساختاریافته، نه نقل‌قول دانشجو).
            room = max(0, budget - (len(title) + 8))
            if room <= 0:
                return [], 0
            body = body[:room].rstrip() + "…"
            cost = len(title) + len(body) + 5
        kept.append((priority, order, title, body))
        used += cost
    kept.sort(key=lambda item: item[1])
    return kept, used


def build_deep_context(store, query: str) -> tuple[str, dict]:
    """زمینه‌ی حالت مدل: متن نظرها + خلاصه‌ی عددی + جدول دروس، با بودجه‌ی منصفانه.

    بودجه‌ی کاراکتری به‌جای بریدن کورکورانه‌ی انتهای متن، این‌گونه تقسیم می‌شود:
    اول سهم محافظت‌شده برای متن خام نظرها (هسته‌ی حالت «تحلیل مدل»)، بعد
    بخش‌های ساختاریافته به ترتیب اهمیت، و در آخر فضای باقی‌مانده دوباره به
    نظرهای بیشتر می‌رسد. هیچ نظر یا بخشی وسط جمله بریده نمی‌شود.
    """
    named = _names_in_query(store, query)
    total_budget = max(DEEP_CONTEXT_CHARS, 400)
    sections: list[tuple[int, int, str, str]] = []
    meta: dict = {"professors": [], "courses": 0, "chars": 0, "aspects": []}
    comment_lists: list[tuple[str, list[str]]] = []

    # جنبه‌های پرسش (نمره/حضور/امتحان/…) برای فیلتر شواهد و دروازه‌ی خودداری.
    aspects: set[str] = set()
    aspect_matcher = None
    cross_guard = None
    try:
        from knowledge.rag import matches_aspects, mentions_other_professor, wanted_aspects

        aspects = wanted_aspects(query)
        aspect_matcher = matches_aspects
        cross_guard = mentions_other_professor
    except ImportError:
        aspects = set()
    meta["aspects"] = sorted(aspects)
    known_names = {p.name for p in store.professors}
    allowed_names = set(named)

    if named:
        digests = []
        for name in named:
            digest, _body = _professor_block(store, name)
            if digest:
                digests.append(digest)
            professor = next((p for p in store.professors if p.name == name), None)
            if professor is not None:
                candidates = _comment_candidates(professor)
                # پرسش جنبه‌دار: نظر خامِ جنبه‌ی دیگر هم نباید به مدل برسد
                # (شاهد حضور و غیاب پاسخ پرسش امتحان/نمره/تدریس نیست)، و نظرِ
                # مقایسه‌ای که نام استاد دیگری را می‌آورد در پرسش تک‌استادی حذف می‌شود.
                if aspects and aspect_matcher is not None:
                    candidates = [c for c in candidates if aspect_matcher(c, aspects)]
                    if cross_guard is not None:
                        candidates = [
                            c
                            for c in candidates
                            if not cross_guard(c, name, known_names, allowed_names)
                        ]
                comment_lists.append((name, candidates))
        sections.append((0, 1, "خلاصه‌ی عددی (این اعداد قابل استناد هستند)", "\n".join(digests)))

        evidence_lines: list[str] = []
        for name in named:
            items = _evidence(store, name, aspects)
            if items:
                evidence_lines.append(f"### {name}\n" + "\n".join(items))
        if evidence_lines:
            sections.append(
                (
                    3,
                    4,
                    "شواهد کلیدی (خلاصه‌ی ماشینی؛ برای قضاوت سریع از این شروع کن)",
                    "\n\n".join(evidence_lines),
                )
            )

        meta["professors"] = named

    # جدول دروس همین استادها (یا درس پرسیده‌شده)
    lines: list[str] = []
    for name in named:
        lines.extend(fallback.courses_for_professor(store, name, limit=6))
    if not lines:
        rows = store.match_courses(store.keywords(query))
        lines = [store.format_course_row(row) for row in rows[:8]]
    if lines:
        sections.append((1, 5, "ارائه‌های این ترم (از جدول رسمی)", "\n".join(lines)))
        meta["courses"] = len(lines)

    info = store.eligibility_info(query)
    if info:
        verdict = "مجاز است" if info["allowed"] else "مجاز نیست"
        sections.append(
            (
                2,
                6,
                "حکم قطعی مجاز بودن (از knowledge_base؛ این خط درست است)",
                f"«{info['course']}» برای ورودی {info['year']}: {verdict} — {info['reason']}",
            )
        )

    # پرسش پیش‌نیاز: چارت درسی منبع رسمی است (به‌ویژه برای درسِ ارائه‌نشده این ترم).
    if fallback.PREREQ_ASK_RE.search(normalize(query)):
        snippet = store._curriculum_snippet(store.keywords(query))
        if snippet:
            sections.append((2, 7, "بخش مرتبط از چارت درسی (منبع رسمی پیش‌نیاز)", snippet))

    if not sections:
        # فقط استادی که نامش صریحاً در پرسش آمده شاهد می‌شود. تطبیق متنیِ اتفاقی
        # (مثلاً واژه‌ی «بهترین» در نظرهای یک استاد) شاهدِ پرسش نیست؛ پیش‌تر
        # شناسنامه‌ی چنین استادِ بی‌ربطی به‌جای پاسخ پرسش به مدل داده می‌شد و
        # ممکن بود به‌عنوان «بهترین استاد» معرفی شود. is_named=False یعنی تطبیق
        # فقط متنی است، پس چنین شناسنامه‌ای اصلاً وارد زمینه نمی‌شود.
        kws = store.keywords(query)
        for professor, is_named in store.match_professors(kws)[:MAX_PROFESSORS]:
            if not is_named:
                continue
            digest, body = _professor_block(store, professor.name)
            if digest:
                sections.append(
                    (
                        0,
                        1,
                        f"شناسنامه‌ی استادِ نام‌برده در پرسش: {professor.name}",
                        digest + "\n" + body[:1500],
                    )
                )

    distilled_text = distilled.compact_block(named)
    if distilled_text:
        sections.append(
            (
                5,
                0,
                "خلاصه‌ی تقطیرشده‌ی آرشیو (بی‌تاریخ؛ ممکن است قدیمی باشد)",
                distilled_text,
            )
        )

    # ادعاهای مستند با منبع/تاریخ/اطمینان و تعارض‌های آشکار؛ جایگزین دانش ساکن نیست،
    # مکمل آن است تا اطلاعات تازه بدون بازآموزی مدل در دسترس باشند.
    if CLAIM_RAG and named:
        try:
            from knowledge.rag import build_claim_context

            claim_context, claim_stats = build_claim_context(
                query, named, max_chars=min(CLAIM_RAG_CHARS, max(600, DEEP_CONTEXT_CHARS // 4))
            )
            if claim_context:
                sections.append(
                    (
                        4,
                        2,
                        "ادعاهای مستند (منبع، تاریخ، اطمینان؛ تعارض‌ها دوطرفه)",
                        claim_context,
                    )
                )
            meta["claim_rag"] = claim_stats
        except ImportError:
            meta["claim_rag"] = {"claims": 0, "conflicts": 0, "sources": []}

    # ۱) خلاصه‌ی عددی (اولویت صفر) همیشه اول بودجه می‌گیرد؛ با بودجه‌ی خیلی
    #    کوچک، نظر خام نباید جای حقایق ساختاریافته را بگیرد.
    protected = sum(
        len(title) + len(body.strip()) + 5
        for priority, _order, title, body in sections
        if priority == 0 and body.strip()
    )
    raw_title_cost = len(RAW_COMMENTS_TITLE) + 4
    comment_cap = max(0, total_budget - protected - raw_title_cost - 2)
    longest_comment = max(
        (len(comment) for _, comments in comment_lists for comment in comments), default=0
    )
    raw_budget = max(int(total_budget * RAW_COMMENT_MIN_SHARE), longest_comment + 3)
    raw_budget = min(raw_budget, comment_cap)
    raw_text, comment_stats = _raw_comment_section(comment_lists, raw_budget)
    if raw_text:
        raw_budget = len(raw_text)

    # ۲) بخش‌های ساختاریافته از باقی بودجه (با احتساب عنوان و جداکننده‌ی نظرها).
    raw_cost = raw_budget + raw_title_cost + 2 if raw_text else 0
    kept, structured_used = _fit_sections(sections, total_budget - raw_cost)

    # ۳) فضای بلااستفاده دوباره به نظرهای بیشتر می‌رسد.
    remaining = total_budget - structured_used - raw_cost
    if raw_text and remaining > 2 and comment_stats["omitted"]:
        raw_text, comment_stats = _raw_comment_section(comment_lists, raw_budget + remaining)
        if len(raw_text) < raw_budget:
            raw_text, comment_stats = _raw_comment_section(comment_lists, raw_budget)

    if raw_text:
        kept.append((9, 9, RAW_COMMENTS_TITLE, raw_text))

    context = "\n\n".join(f"## {title}\n{body}" for _, _, title, body in kept)
    # سقف نهایی فقط نگهبان است؛ چیدمان بالا باید همیشه زیر بودجه بماند.
    if len(context) > total_budget:
        context = context[:total_budget].rstrip() + "\n… (ادامه‌ی متن بریده شد)"
    meta["comments"] = comment_stats
    meta["chars"] = len(context)
    return context, meta


# ---------------------------------------------------------------- اعتبارسنجی

TIME_RE = re.compile(r"\d{1,2}:\d{2}")
YEAR_RE = re.compile(r"\b(1[34]\d{2})\b")
SCORE_RE = re.compile(r"(\d{1,2}(?:\.\d)?)\s*(?:از|/)\s*10\b")
BIG_NUM_RE = re.compile(r"\b\d{3,}\b")
LATIN_RE = re.compile(r"[A-Za-z]{2,}")


def _ascii(text: str) -> str:
    """ارقام فارسی و عربی را به لاتین برمی‌گرداند تا مقایسه‌ی عددی امن باشد."""
    return re.sub(r"[ \t\u200c]+", " ", text.translate(fallback.TO_ASCII))


def verify_analysis_text(text: str, context: str) -> tuple[bool, str]:
    """آیا تحلیل مدل با داده سازگار است؟

    سخت‌گیری روی چیزهایی است که مدل کوچک زیاد می‌سازد و به تصمیم دانشجو آسیب
    می‌زند: ساعت کلاس، سال ورودی، امتیاز. شمارش‌های کوچک (تعداد نظر) آزادند،
    چون خودمان در «خلاصه‌ی عددی» به مدل داده‌ایم.
    """
    if not text.strip():
        return False, "خالی"
    # خودداری صادقانه مجاز است: زمینه‌ی طولانی لزوماً شاهدِ جنبه‌ی پرسش نیست.
    # (رفتار قبلی «اطلاعات موجود نیست» را رد می‌کرد و مدل را به جواب بی‌پشتوانه هل می‌داد.)
    abstaining = any(marker in text for marker in ABSTENTION_MARKERS)

    ctx = _ascii(context)
    out = _ascii(text)

    ctx_times = set(TIME_RE.findall(ctx))
    made_up_times = [t for t in TIME_RE.findall(out) if t not in ctx_times]
    if made_up_times:
        return False, f"ساعت ساختگی: {', '.join(made_up_times[:3])}"

    ctx_years = set(YEAR_RE.findall(ctx))
    made_up_years = [y for y in YEAR_RE.findall(out) if y not in ctx_years]
    if made_up_years:
        return False, f"سال ساختگی: {', '.join(made_up_years[:3])}"

    # امتیاز باید عیناً در داده باشد؛ «۴ از ۱۰» وقتی داده «۹.۶» دارد ساختگی است.
    for score in SCORE_RE.findall(out):
        variants = {score}
        if "." in score:
            variants.add(score.rstrip("0").rstrip("."))
        if not any(re.search(rf"(?<![\d.]){re.escape(v)}(?![\d])", ctx) for v in variants):
            return False, f"امتیاز ساختگی: {score}"

    # خروجی مدل باید فارسی باشد؛ حروف لاتین نشانه‌ی متن مخدوش است
    # (در اجرای واقعی «آذرaboالقاسمی» تولید شد).
    latin = LATIN_RE.findall(text)
    if latin:
        return False, f"خروجی غیرفارسی/مخدوش: {', '.join(latin[:3])}"

    fake_big = [n for n in BIG_NUM_RE.findall(out) if n not in ctx]
    if fake_big:
        return False, f"عدد بزرگ ناموجود در داده: {', '.join(fake_big[:3])}"

    if len(text.strip()) < 25 and not abstaining:
        return False, "خیلی کوتاه"
    return True, "ok"


# ---------------------------------------------------------------- اجرا


def shorter_context(context: str, ratio: float = 0.5) -> str:
    """نسخه‌ی کوتاه‌تر زمینه، بریده در مرز بخش‌ها نه وسط جمله‌ی نظرها.

    تلاش دوم مدل کوچک با زمینه‌ی کوتاه‌تر انجام می‌شود؛ بریدن کاراکتری می‌توانست
    نیمی از قضاوت یک دانشجو را به مدل بدهد و همان مشکل «متن نصفه» را برگرداند.
    """
    limit = max(1, int(len(context) * ratio))
    cut = context.rfind("\n\n", 0, limit)
    return context[: cut if cut > limit // 2 else limit].rstrip()


def _local_ready() -> bool:
    """آیا Ollama محلی در دسترس است و مدل تنظیم‌شده را دارد؟"""
    return llm.server_reachable(timeout=2) and llm.model_is_available(timeout=2)


def _uses_cloud(provider: str) -> bool:
    """آیا این درخواست از API (Dahl) می‌رود؟

    در حالت «تحلیل بدون سانسور» درخواست deep/local فقط محلی است؛ در حالت‌های
    قدیمی، اگر مدل محلی در دسترس نباشد و کلید API تنظیم شده باشد، از API استفاده می‌کند.
    """
    if provider == "api":
        return True
    if provider in ("deep", "local"):
        return not UNCENSORED_LOCAL_ONLY and api_llm.enabled() and not _local_ready()
    return False


def provider_label(provider: str) -> str:
    return api_llm.model_label() if _uses_cloud(provider) else llm.MODEL_NAME


def _generate(provider: str, messages: list[dict]) -> str:
    """درخواست را به مدل محلی یا سرویس ابری می‌فرستد (یکسان‌سازی‌شده)."""
    if _uses_cloud(provider):
        return api_llm.generate(
            messages,
            max_tokens=api_llm.API_MAX_TOKENS,
            temperature=0.2,
            timeout=api_llm.API_TIMEOUT,
        )
    return llm.generate(
        messages,
        max_tokens=DEEP_MAX_TOKENS,
        num_ctx=DEEP_NUM_CTX,
        timeout=DEEP_TIMEOUT,
        temperature=0.3,
    )


def _early_result(
    query: str, provider: str, started: float, text: str, kind: str, meta: dict
) -> dict:
    """پاسخ قطعی/روشن‌سازی/خودداری بدون فراخوانی مدل (model_called=False)."""
    return {
        "ok": True,
        "text": text,
        "reason": kind,
        kind: True,
        "model_called": False,
        "model_failed": False,
        "elapsed": round(time.time() - started, 1),
        "meta": meta,
        "raw": "",
        "provider": provider,
    }


# پرسش مجاز بودن: سال ورودی + واژه‌ی اجازه/اخذ. حکم باید قطعی از جدول باشد، نه مدل.
ELIGIBILITY_ASK_RE = re.compile(
    r"مجاز|مجز|اجازه|اخذ|بردارم|بگیرم|میتونم|می تونم|می توانم|میشه|می شه|ثبت نام|انتخاب واحد"
)


def _eligibility_gate(store, query: str) -> tuple[str, str] | None:
    """پرسش «مجاز بودن» با هویت درسِ حل‌نشده ⇒ حل در کل جدول رسمی، نه واگذاری به مدل.

    اگر سازوکار رسمی (eligibility_info) خودش درس را شناخته، None تا مسیر موجود
    (حکم قطعی در زمینه + نگهبان نقض) دست‌نخورده بماند. وگرنه نام کوتاه/مبهم را در
    کل جدول حل می‌کنیم: یک تطبیق ⇒ پاسخ ساختاریافته؛ چند یا صفر ⇒ روشن‌سازی.
    """
    if store.eligibility_info(query):
        return None
    nq = normalize(query)
    years = sorted(set(re.findall(r"\b(140[0-9])\b", nq)))
    if not years or not ELIGIBILITY_ASK_RE.search(nq):
        return None
    candidates = store.resolve_course_candidates(query)
    if len(candidates) == 1:
        info = store.eligibility_info(f"آیا {candidates[0]} برای ورودی {years[0]} مجاز است؟")
        if info:
            return fallback.eligibility_answer(store, info), "structured"
        return None
    if len(candidates) > 1:
        listed = "\n".join(f"• {c}" for c in candidates[:6])
        return (
            "❓ چند درس با این نام در جدول رسمی هست؛ کدام را می‌پرسی؟\n"
            f"{listed}\nنام دقیق درس را بنویس تا حکم مجاز بودن را از جدول رسمی بگویم.",
            "clarification",
        )
    return (
        "❓ نام این درس را در جدول رسمی این ترم پیدا نکردم.\n"
        "نام دقیق درس (با شماره‌اش) را بنویس تا حکم مجاز بودن را از جدول رسمی بگویم؛ "
        "بدون نام دقیق، حکم قطعی نمی‌دهم.",
        "clarification",
    )


def analyze(store, query: str, provider: str = "local") -> dict:
    """تحلیل کامل با مدل. خروجی همیشه یک dict است؛ خطا استثنا نمی‌دهد.

    provider: "local" = Ollama روی همان ماشین، "api" = سرویس سازگار با OpenAI.

    دروازه‌های پیش از مدل (دقت بر سرعت مقدم است):
    ۱) پرسش مبهم (نام مشترک/ضمیر بی‌مرجع/استاد ناشناخته) ⇒ سوال روشن‌سازی؛
    ۲) پرسش مجاز بودن با هویت درسِ حل‌نشده ⇒ حل در جدول رسمی یا روشن‌سازی؛
    ۳) حقیقت رسمی درس (پیش‌نیاز/واحد/تاریخ امتحان) ⇒ پاسخ ساختاریافته از جدول؛
    ۴) پرسش جنبه‌دار بدون هیچ شاهد مرتبط ⇒ خودداری صادقانه.
    """
    started = time.time()

    clarify = _clarification(store, query)
    if clarify:
        return _early_result(query, provider, started, clarify, "clarification", {"professors": []})

    eligibility = _eligibility_gate(store, query)
    if eligibility:
        text, kind = eligibility
        return _early_result(query, provider, started, text, kind, {"professors": []})

    facts = fallback.official_facts_answer(store, query)
    if facts:
        text, kind = facts
        return _early_result(query, provider, started, text, kind, {"professors": []})

    context, meta = build_deep_context(store, query)
    meta["provider"] = provider

    if not context.strip():
        return {
            "ok": False,
            "text": "",
            "reason": "برای این پرسش داده‌ای پیدا نشد",
            "no_data": True,
            "model_called": False,
            "model_failed": False,
            "elapsed": 0.0,
            "meta": meta,
            "raw": "",
            "provider": provider,
        }

    aspects = set(meta.get("aspects") or [])
    named = meta.get("professors") or []
    if named and aspects and not _aspect_evidence_exists(store, named, aspects):
        meta["abstained_reason"] = "no_relevant_evidence"
        return _early_result(
            query, provider, started, _abstention_text(named, aspects), "abstained", meta
        )

    try:
        raw = _generate(provider, build_analysis_messages(query, context))
    except (llm.LLMError, api_llm.APIError) as exc:
        return {
            "ok": False,
            "text": "",
            "reason": str(exc),
            "model_failed": True,
            "elapsed": round(time.time() - started, 1),
            "meta": meta,
            "raw": "",
            "provider": provider,
        }
    except Exception as exc:
        return {
            "ok": False,
            "text": "",
            "reason": f"خطای پیش‌بینی‌نشده: {exc}",
            "model_failed": True,
            "elapsed": round(time.time() - started, 1),
            "meta": meta,
            "raw": "",
            "provider": provider,
        }

    text = fallback.sanitize_model_text(raw, allow_verdict=True, limit=2500)
    ok, why = verify_analysis_text(text, context)
    if not ok and len(context) > 3000:
        # مدل کوچک گاهی در زمینهٔ بلند گم می‌شود؛ بدون تضعیف اعتبارسنجی،
        # یک بار با زمینهٔ کوتاه‌تر (حقایق ساختاریافته و ادعاهای مستند حفظ می‌شوند) تلاش می‌کنیم.
        try:
            short = shorter_context(context)
            raw2 = _generate(provider, build_analysis_messages(query, short))
            text2 = fallback.sanitize_model_text(raw2, allow_verdict=True, limit=2500)
            ok2, why2 = verify_analysis_text(text2, short)
            if ok2:
                raw, text, ok, why, context = raw2, text2, ok2, why2, short
        except (llm.LLMError, api_llm.APIError):
            pass
    # حکم قطعیِ ساختاریافته نباید توسط مدل نقض شود (حقیقت رسمی بر مدل مقدم است).
    if ok:
        info = store.eligibility_info(query)
        if info:
            opposite = "مجاز نیست" if info["allowed"] else "مجاز است"
            if re.search(rf"(?<!غیر)\b{opposite}", text):
                ok, why, text = False, "مدل حکم قطعی مجاز بودن را نقض کرد", ""

    result = {
        "ok": ok,
        "text": text if ok else "",
        "reason": why,
        "model_called": True,
        "model_failed": False,
        "elapsed": round(time.time() - started, 1),
        "meta": meta,
        "raw": raw,
        "model": provider_label(provider),
        "provider": provider,
        "stats": dict(api_llm.LAST_STATS if _uses_cloud(provider) else llm.LAST_STATS),
    }
    return result
