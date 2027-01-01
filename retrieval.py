"""
آماده‌سازی «زمینه» (context) برای مدل محلی.

مدل‌های کوچک مثل gemma3:4b فقط چند هزار توکن زمینه را به‌خوبی مدیریت می‌کنند،
بنابراین به‌جای ریختن کل دیتا در پرامپت (که در نسخه‌ی قبلی ~۱۸۰هزار کاراکتر می‌شد)
فقط مرتبط‌ترین بخش‌ها انتخاب و با بودجه‌ی مشخص بریده می‌شوند.

متغیرهای محیطی:
    MAX_CONTEXT_CHARS     سقف کل متن زمینه        (پیش‌فرض: 4000)
    MAX_PROFESSOR_BLOCKS  حداکثر شناسنامه‌ی استاد  (پیش‌فرض: 2)
    MAX_COURSE_ROWS       حداکثر ردیف درس          (پیش‌فرض: 5)
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

import pandas as pd
from pypdf import PdfReader

MAX_CONTEXT_CHARS = int(os.getenv("MAX_CONTEXT_CHARS", "4000"))
MAX_PROFESSOR_BLOCKS = int(os.getenv("MAX_PROFESSOR_BLOCKS", "2"))
MAX_COURSE_ROWS = int(os.getenv("MAX_COURSE_ROWS", "5"))
MAX_PROF_BLOCK_CHARS = 900
MAX_CURRICULUM_CHARS = 1000
MAX_COURSE_INDEX_CHARS = 1200

# ---------------------------------------------------------------- نرمال‌سازی

_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")

STOPWORDS = set(
    """و در به از که این آن را با برای هم یا اگر چه چی کی کدوم کدام است هست هستند بود شود
    میشه می‌شه بشه کن بکن بگو بگید بگوین لطفا سلام ممنون مرسی بله نه خیر
    استاد استادش استادم استادای اساتید دکتر درس درسش درسم درسه ترم ترمه ترمی
    ارائه ارایه نظر نظرت نظری درباره مورد راجع راجب بهم من تو شما ما اون اینا اینو
    چطوره چطور چطوری خوبه خوب بد چیه نیست هستش داشتم داشته بگیرم بردارم اخذ اخذش
    واحد واحده واحدم چند چندتا کجا کِی کی چرا آیا میخوام می‌خوام میخواستم میشه
    یکی یه یه‌کم خیلی بچه بچه‌ها بچه ها دوستان کسی کسی‌ میدونه می‌دونه بدونم بگین
    اطلاعات راهنمایی کمک لطفاً دوست داشتم داشتید دارید کردم کردم کدام ای
    کلاس کیه چیه چطور
    استادی استادیه استادش هستن هستید چجور چجوری بگی بگه کسی بچه
    هستی هستم هستیم هستن هستید میدی میدم میدین میدیم میده میدن بدن بده بدم
    میدادی میداد می‌دادی می‌داد دادی داد دادم دادن نمی‌گیرم نمیگیرم بگیر
    داری داره دارند داشت داشتند باشید باشم باشه باشن بودیم بودید
    بدهکار درسا درسی درسمه واحدا واحدی چنده چقدر""".split()
)


# پیشوندهای رایج نام درس که دانشجو معمولاً در پرسش حذف می‌کند
COURSE_PREFIX = {
    "مقدمه",
    "ای",
    "بر",
    "آشنایی",
    "با",
    "اصول",
    "مبانی",
    "کلیات",
    "درس",
}


def normalize(text) -> str:
    """ی/ك عربی، نیم‌فاصله، اعداد فارسی و علائم را یکدست می‌کند."""
    if not isinstance(text, str):
        if text is None:
            return ""
        text = str(text)
    t = text.translate(_DIGITS)
    t = t.replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ").replace("\u200f", " ")
    # «آ/أ/إ» و «ا» در نوشتن نام درس‌ها جابه‌جا می‌شوند («کارآموزی» و «کاراموزی»).
    # بی‌یکسان‌شدنشان یعنی پرسش درس به ردیف اشتباه می‌خورد.
    t = t.replace("آ", "ا").replace("أ", "ا").replace("إ", "ا")
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip().lower()


# واژه‌های عددی که بخشی از نام درس‌اند («کارآموزی ۱»، «ریاضی عمومی ۲») نباید
# با فیلتر «عدد کوتاه» حذف شوند؛ وگرنه پیام درس با درس دیگر یکی می‌شود.
COURSE_NUMBER_PREFIXES = (
    "کاراموزی",  # شکل نرمال‌شده‌ی «کارآموزی» (آ → ا)
    "کارآموزی",
    "کارگاه",
    "ریاضی",
    "آزمایشگاه",
    "زبان",
    "تربیت",
    "فیزیک",
    "شیمی",
)


def keywords(text: str, min_len: int = 2) -> list[str]:
    out: list[str] = []
    tokens = normalize(text).split()
    for index, tok in enumerate(tokens):
        if tok in STOPWORDS:
            continue
        if tok.isdigit() and len(tok) < 3:
            # «کارآموزی ۱» ⇒ عدد حفظ شود، ولی «معدل ۱۷» عدد بی‌ربط است.
            # پذیرش «عددِ بی‌همراه» فقط برای واژه‌های تک‌عددِ واقعی («علی ۲»)
            # خطرناک است، پس دقیقاً فقط بعد از پیشوندهای شناخته‌شده می‌آید.
            previous = tokens[index - 1] if index else ""
            if not any(previous.startswith(prefix) for prefix in COURSE_NUMBER_PREFIXES):
                continue
        elif len(tok) < min_len:
            continue
        # تک‌رقمی‌ها فقط همراه با پیشوند درس نگه داشته می‌شوند و امتیاز
        # تطبیق هم بالاست؛ حذفشان از کلیدواژه باعث «اشتباه گرفتن دو درس» می‌شد.
        if tok not in out:
            out.append(tok)
    return out


def estimate_tokens(text: str) -> int:
    """تخمین محافظه‌کارانه برای فارسی (~۳ کاراکتر در هر توکن)."""
    return int(len(text) / 3)


# ---------------------------------------------------------------- بارگذاری


@dataclass
class Professor:
    name: str
    norm_name: str
    body: str
    norm_body: str
    comments: list[str] = field(default_factory=list)
    dropped_comments: int = 0


LINK_RE = re.compile(r"(?:https?://|t\.me/)\S+")


def is_link_spam(text: str) -> bool:
    """پیام‌هایی که فهرست لینک گروه/کانال‌اند و ارزش اطلاعاتی ندارند."""
    links = LINK_RE.findall(text)
    if not links:
        return False
    # دو لینک یا بیشتر ⇒ قطعاً «لیست لینک» است، نه ارزیابی استاد
    if len(links) >= 2:
        return True
    stripped = LINK_RE.sub(" ", text)
    words = [w for w in re.sub(r"[^\w\s]", " ", stripped).split() if len(w) > 2]
    return len(" ".join(words)) < 60


def clean_comments(body: str) -> tuple[list[str], int]:
    """نظرات مفید را جدا می‌کند؛ خروجی: (نظرات، تعداد پیام‌های حذف‌شده)."""
    kept: list[str] = []
    dropped = 0
    for line in body.splitlines():
        m = re.match(r"^\s*\d+\.\s*(.*)$", line)
        text = (m.group(1) if m else line).strip()
        if not text or set(text) <= {"=", " "} or text == "نظر مفیدی ثبت نشده است.":
            continue
        if is_link_spam(text):
            dropped += 1
            continue
        # حذف تبلیغ ربات/کانال که انتهای فرم‌های استادشناسی چسبیده است
        text = re.split(r"برای ارسال فرم|@tahqiqat_bot|کانال استاد شناسی", text)[0]
        text = re.sub(r"\s{2,}", " ", LINK_RE.sub("", text)).strip()
        text = re.sub(r"[📣🤖🔗🆔]+\s*$", "", text).strip()
        text = re.sub(r"[-–—=]{3,}", " ", text).strip()
        if len(text) < 15:
            dropped += 1
            continue
        if text not in kept:
            kept.append(text)
    return kept, dropped


_SCHED_DAY_RE = re.compile(
    r"(یکشنبه|سه\s*شنبه|چهارشنبه|پنجشنبه|دوشنبه|شنبه|جمعه)\s*از\s*(\d{1,2}:\d{2})\s*تا\s*(\d{1,2}:\d{2})"
)
_TIME_RE = re.compile(r"\d{1,2}:\d{2}")
_DAY_NAMES = ("یکشنبه", "سه شنبه", "چهارشنبه", "پنجشنبه", "دوشنبه", "شنبه", "جمعه")


def fa_digits(text: str) -> str:
    """ارقام لاتین را برای نمایش به فارسی تبدیل می‌کند (فقط متن، نه کلید)."""
    return str(text).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def short_schedule(raw) -> str:
    """«پنجشنبه ۰۸:۰۰–۱۰:۳۰» از یک رشته‌ی زمان‌بندی جدول."""
    text = str(raw or "").replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    text = re.sub(r"\s+", " ", text)
    parts = _SCHED_DAY_RE.findall(text)
    if not parts:
        return ""
    fa = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
    seen: dict[str, list[str]] = {}
    order: list[str] = []
    for day, start, end in parts:
        day = re.sub(r"\s+", " ", day)
        if day not in seen:
            seen[day] = []
            order.append(day)
        seen[day].append(f"{start.translate(fa)}–{end.translate(fa)}")
    return "؛ ".join(f"{day} {' و '.join(seen[day])}" for day in order)


def schedule_parts(raw) -> tuple[set[str], set[str]]:
    """(روزها، ساعت‌ها) از یک رشته‌ی زمان‌بندی یا خط knowledge_base."""
    text = str(raw or "").replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    text = re.sub(r"\s+", " ", text)
    days: set[str] = set()
    times: set[str] = set()
    for day, start, end in _SCHED_DAY_RE.findall(text):
        days.add(re.sub(r"\s+", " ", day))
        times.update((start, end))
    if not days:
        for day in _DAY_NAMES:
            if day in text:
                days.add(day)
                break
    if not times:
        times.update(_TIME_RE.findall(text))
    return days, times


OPINION_MARKERS = (
    "راحت",
    "سخت",
    "نمره",
    "حضور",
    "غیاب",
    "امتحان",
    "میان‌ترم",
    "میانترم",
    "پایان‌ترم",
    "جزوه",
    "تدریس",
    "اکی",
    "اوکی",
    "عالی",
    "خوب",
    "بد ",
    "افتضاح",
    "پاس",
    "تشریحی",
    "تست",
    "پیشنهاد",
    "تعریف",
    "گیر",
    "سختگیر",
    "منصف",
    "واقعا",
    "بنظرم",
    "به نظر",
    "تجربه",
    "داشتم",
    "برداشتم",
    "ارائه",
    "حذف",
    "اضافه",
    "نمره‌دهی",
    "تصحیح",
)
QUESTION_MARKERS = ("؟", "?", "چجور", "چطور", "کسی", "چیه", "میدونه", "می‌دونه", "داره")


def prioritize_comments(comments: list[str]) -> list[str]:
    """نظرات حاوی ارزیابی واقعی را بالا می‌آورد؛ سوال‌های خالی را پایین."""

    def score(text: str) -> int:
        t = text.lower()
        pts = sum(2 for m in OPINION_MARKERS if m in t)
        if any(qm in t for qm in QUESTION_MARKERS):
            pts -= 3
        if len(t) > 40:
            pts += 1
        return pts

    return sorted(comments, key=score, reverse=True)


@dataclass
class DataStore:
    base_dir: str = "."
    courses: pd.DataFrame | None = None
    professors: list[Professor] = field(default_factory=list)
    curriculum: str = ""
    knowledge: str = ""
    log: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._load_courses()
        self._load_professors()
        self._load_curriculum()
        self._load_knowledge()
        self._parse_rules()

    # ---------- فایل‌ها

    def _path(self, name: str) -> str:
        return os.path.join(self.base_dir, name)

    def _load_courses(self) -> None:
        try:
            df = pd.read_excel(self._path("courses.xlsx"))
            df = df.fillna("")
            self.courses = df
            self.log.append(f"✅ جدول دروس: {len(df)} ردیف بارگذاری شد.")
        except Exception as exc:
            self.courses = None
            self.log.append(f"⚠️ خطا در خواندن courses.xlsx: {exc}")

    def _load_professors(self) -> None:
        try:
            with open(self._path("professors.txt"), encoding="utf-8") as f:
                raw = f.read()
        except OSError as exc:
            self.log.append(f"⚠️ خطا در خواندن professors.txt: {exc}")
            return

        header = re.compile(r"^===\s*شناسنامه استاد:\s*(.+?)\s*===\s*$", re.MULTILINE)
        hits = list(header.finditer(raw))
        blocks: list[tuple[str, str]] = []
        if hits:
            for i, m in enumerate(hits):
                end = hits[i + 1].start() if i + 1 < len(hits) else len(raw)
                body = raw[m.end() : end]
                body = re.sub(r"^=+\s*$", "", body, flags=re.MULTILINE)
                body = re.sub(r"^تعداد نظرات:.*$", "", body, flags=re.MULTILINE)
                body = re.sub(r"\n{2,}", "\n", body).strip()
                if body:
                    blocks.append((m.group(1).strip(), body))
        else:
            # سازگاری با فایل‌های قدیمی که با --- جدا شده‌اند
            blocks = [
                (f"بلوک {i + 1}", b.strip())
                for i, b in enumerate(raw.split("\n---\n"))
                if b.strip()
            ]

        self.professors = []
        total_dropped = 0
        for name, body in blocks:
            comments, dropped = clean_comments(body)
            total_dropped += dropped
            clean_body = "\n".join(comments) if comments else "نظر مفیدی ثبت نشده است."
            self.professors.append(
                Professor(
                    name=name,
                    norm_name=normalize(name),
                    body=clean_body,
                    norm_body=normalize(clean_body),
                    comments=comments,
                    dropped_comments=dropped,
                )
            )
        self.log.append(
            f"✅ {len(self.professors)} شناسنامه‌ی استاد بارگذاری شد "
            f"({total_dropped} پیام لینکی/تکراری حذف شد)."
        )

    def _load_curriculum(self) -> None:
        try:
            reader = PdfReader(self._path("curriculum.pdf"))
            self.curriculum = "\n".join(
                (page.extract_text() or "") for page in reader.pages
            ).strip()
            self.log.append(f"✅ چارت درسی: {len(self.curriculum)} کاراکتر.")
        except Exception as exc:
            self.curriculum = ""
            self.log.append(f"⚠️ خطا در خواندن curriculum.pdf: {exc}")

    def _load_knowledge(self) -> None:
        try:
            with open(self._path("knowledge_base.txt"), encoding="utf-8") as f:
                self.knowledge = f.read().strip()
            self.log.append(f"✅ قوانین ورودی‌ها: {len(self.knowledge)} کاراکتر.")
        except OSError as exc:
            self.knowledge = ""
            self.log.append(f"⚠️ خطا در خواندن knowledge_base.txt: {exc}")

    # ---------- انتخاب بخش‌های مرتبط

    def _name_owner_counts(self) -> dict[str, int]:
        """تعداد استادهایی که هر توکن نام بین آن‌ها مشترک است."""
        counts: dict[str, int] = {}
        for prof in self.professors:
            for token in set(prof.norm_name.split()):
                counts[token] = counts.get(token, 0) + 1
        return counts

    def ambiguous_names(self, kws: list[str]) -> tuple[list[Professor], list[str]]:
        """استادهایی که سوال فقط با نام مشترکشان («محمد»، «رضا») به آن‌ها اشاره کرده.

        این توکن‌ها بین چند استاد مشترک‌اند، پس سوال را مشخص نمی‌کنند.
        """
        owners = self._name_owner_counts()
        wanted = {token for token, count in owners.items() if count > 1} & set(kws)
        if not wanted:
            return [], []
        hits = [prof for prof in self.professors if wanted & set(prof.norm_name.split())]
        return sorted(hits, key=lambda prof: prof.name), [kw for kw in kws if kw in wanted]

    def _top_professors(self, kws: list[str], limit: int) -> tuple[list[Professor], bool]:
        """مرتبط‌ترین شناسنامه‌ها و این‌که آیا نام استاد صریحاً در سوال آمده یا نه."""
        if not kws or not self.professors:
            return [], False
        owners = self._name_owner_counts()
        scored: list[tuple[int, int, Professor]] = []
        for prof in self.professors:
            name_score = 0
            body_score = 0
            for kw in kws:
                # غلط محاوره‌ای/پسوند اضافه در نام: «رحیمه» → «رحیم».
                # توکن مشترک بین چند استاد («محمد») نام را مشخص نمی‌کند؛ وگرنه
                # پرسش با نام کوچک، چند استاد بی‌ربط را «صریحاً پرسیده‌شده» می‌کند.
                name_tokens = prof.norm_name.split()
                name_hit = kw in name_tokens and owners.get(kw) == 1
                if not name_hit and len(kw) >= 5 and kw.endswith("ه"):
                    stripped = kw[:-1]
                    name_hit = stripped in name_tokens and owners.get(stripped) == 1
                if name_hit:
                    name_score += 12
                hits = prof.norm_body.count(kw)
                if hits:
                    body_score += min(hits, 6)
            if name_score or body_score:
                scored.append((name_score, body_score, prof))
        if not scored:
            return [], False

        # اگر سوال مستقیماً اسم استاد(هایی) را آورده، فقط همان‌ها (به‌علاوه‌ی
        # حداکثر یک مورد از تطابق متنی قوی) آورده شود تا نویز کم شود.
        named = sorted((s for s in scored if s[0] > 0), key=lambda x: x[0], reverse=True)
        if named:
            # هر استادی که نامش با واژه‌ای یکتا در پرسش آمده، «صریحاً پرسیده شده»
            # است — حتی اگر نام استاد دیگری بلندتر باشد و امتیاز بیشتری بگیرد.
            # آستانه‌ی نسبیِ پیشین، «رضا کارگر» را در «رضا بیات تاجور یا رضا
            # کارگر» حذف می‌کرد و مقایسه به یک استاد خلاصه می‌شد.
            named = [s for s in named if s[0] >= 12]
            # بلوک‌هایی که فقط «در ضمن» اسم استاد را دارند (مثل فهرست لینک) حذف می‌شوند
            return [p for _, _, p in named[:limit]], True

        scored.sort(key=lambda x: x[1], reverse=True)
        best = scored[0][1]
        keep = [s for s in scored if s[1] >= max(2, best * 0.35)]
        return [p for _, _, p in keep[:limit]], False

    def _course_match_score(self, row: pd.Series, kws: list[str]) -> int:
        name_tokens = set(normalize(str(row.get("نام درس", ""))).split())
        haystack = normalize(f"{row.get('نام درس', '')} {row.get('استاد', '')}")
        score = 0
        for kw in kws:
            if kw not in haystack:
                continue
            score += 3 if len(kw) >= 4 else 2
            # عدد درس («کارآموزی ۱» در برابر «کارآموزی ۲») تفاوت را می‌سازد
            if kw.isdigit() and kw in name_tokens:
                score += 3
        return score

    @staticmethod
    def _course_match_hits(row: pd.Series, kws: list[str]) -> tuple[int, float]:
        """(تعداد کلیدواژه‌های یافته‌شده، نسبت پوشش نام درس).

        اعداد بخشی از نام درس‌اند («کارآموزی ۱» در برابر «کارآموزی ۲»)؛ اگر
        «کارآموزی ۲» با «کارآموزی ۱» یکی گرفته شود، دانشجو برنامه‌ی درس
        اشتباهی می‌بیند. برای همین عدد در نام درس باید عیناً در پرسمان باشد.
        """
        name_tokens = set(normalize(str(row.get("نام درس", ""))).split())
        haystack = normalize(f"{row.get('نام درس', '')} {row.get('استاد', '')}")
        hits = [kw for kw in kws if kw in haystack]
        if not name_tokens:
            return len(hits), 0.0
        in_name = [kw for kw in hits if kw in name_tokens]
        return len(hits), len(in_name) / len(name_tokens)

    @staticmethod
    def _course_number_conflicts(row: pd.Series, kws: list[str]) -> bool:
        """نام درس عدد دارد ولی پرسمان عدد دیگری خواسته است؟"""
        name_numbers = set(re.findall(r"\d+", normalize(str(row.get("نام درس", "")))))
        if not name_numbers:
            return False
        query_numbers = set(re.findall(r"\d+", " ".join(kws)))
        if not query_numbers:
            # «کارآموزی» بدون عدد هم نامشخص است، ولی نمایش بهترین تطابق
            # بهتر از سکوت است؛ تنها وقتی عدد صریحاً متفاوت است رد می‌کنیم.
            return False
        return not (name_numbers & query_numbers)

    def _top_courses(self, kws: list[str], limit: int) -> list[pd.Series]:
        if self.courses is None or not kws:
            return []
        scored = []
        for _, row in self.courses.iterrows():
            score = self._course_match_score(row, kws)
            if score <= 0:
                continue
            hits, coverage = self._course_match_hits(row, kws)
            # یک کلیدواژه‌ی تنها فقط وقتی کافی است که تقریباً کل نام درس را
            # بسازد؛ وگرنه «تحقیق در عملیات» به «روش تحقیق و گزارش نویسی» می‌چسبد.
            if hits >= 2 or coverage >= 0.5 or len(kws) <= 1:
                scored.append((score, row))
        scored.sort(key=lambda x: x[0], reverse=True)

        # پرسش با عدد درس («کارآموزی ۱») باید ردیف درست را جلو بیندازد، نه
        # ردیفی که فقط عددی مشترک دارد («احتمال ۱»). تعارض عدد صریح، ردیف را
        # فقط وقتی کنار می‌گذارد که تطابق عددی دیگری وجود داشته باشد.
        has_number_match = any(
            self._course_has_number(row, kws) and not self._course_number_conflicts(row, kws)
            for _, row in scored
        )
        if has_number_match:
            preferred = [
                (score, row)
                for score, row in scored
                if self._course_has_number(row, kws) and not self._course_number_conflicts(row, kws)
            ]
            if preferred:
                return [row for _, row in preferred[:limit]]

        return [row for _, row in scored if not self._course_number_conflicts(row, kws)][:limit]

    @staticmethod
    def _course_has_number(row: pd.Series, kws: list[str]) -> bool:
        """آیا عدد صریح پرسمان عیناً در نام این درس هم هست؟"""
        name_tokens = set(normalize(str(row.get("نام درس", ""))).split())
        return any(kw.isdigit() and kw in name_tokens for kw in kws)

    # ---------- بررسی قطعی مجاز بودن درس (بدون اتکا به مدل)

    def _canonical_course_name(self, course: str) -> str:
        """املای نام درس را با جدول دروس یکی می‌کند.

        نام یک درس در `knowledge_base.txt` و `courses.xlsx` همیشه یکسان نوشته
        نمی‌شود («ساختمان داده و الگوریتم ها» در برابر «ساختمان داده ها و
        الگوریتم ها»). بی‌یکسان‌شدن نام یعنی قانون محدودیت ورودی بی‌صدا کنار
        گذاشته می‌شود و ربات برای همه‌ی ورودی‌ها «مجاز است» می‌گوید.
        """
        if not course or self.courses is None:
            return course
        table_names = {
            normalize(str(name)) for name in self.courses.get("نام درس", []) if str(name).strip()
        }
        if course in table_names:
            return course
        tokens = set(course.split())
        if not tokens:
            return course
        candidates = [
            (len(name_tokens - tokens), name)
            for name in table_names
            if (name_tokens := set(name.split())) and tokens <= name_tokens
        ]
        if not candidates:
            return course
        candidates.sort()
        extra, best = candidates[0]
        # دو نام هم‌فاصله ⇒ حدس نمی‌زنیم؛ همان املای دانش‌نامه می‌ماند
        if len(candidates) > 1 and candidates[1][0] == extra:
            return course
        return best

    def _parse_rules(self) -> None:
        """نقشه‌ی «نام درس ← سال‌هایی که درس فقط برای آن‌ها مجاز است»."""
        self.entry_rules: dict[str, set[str]] = {}
        self.entry_rules_prof: dict[tuple[str, str], set[str]] = {}
        # (درس، استاد، روزها، ساعت‌ها) ← سال‌های مجاز
        self.restrictions: dict[tuple, set[str]] = {}
        if not self.knowledge:
            return
        current_year: str | None = None
        for raw in self.knowledge.splitlines():
            line = raw.strip()
            if not line:
                continue
            m = re.match(r"^دروس ویژه دانشجویان ورودی\s*([0-9]{4})", normalize(line))
            if m:
                current_year = m.group(1)
                continue
            if line.startswith("دروسی که") or "قابل اخذ هستند" in line:
                current_year = None
                continue
            if not (current_year and " - " in line):
                continue
            parts = [part.strip() for part in line.split(" - ", 2)]
            course = self._canonical_course_name(normalize(parts[0]))
            if not course:
                continue
            self.entry_rules.setdefault(course, set()).add(current_year)
            professor = normalize(parts[1]) if len(parts) > 1 else ""
            if professor:
                self.entry_rules_prof.setdefault((course, professor), set()).add(current_year)
            if len(parts) > 2:
                days, times = schedule_parts(parts[2])
                key = (course, professor, frozenset(days), frozenset(times))
                self.restrictions.setdefault(key, set()).add(current_year)

    def _rule_years_for_row(self, course: str, row) -> set[str] | None:
        """سال‌های مجاز برای یک ردیف مشخص جدول (None = محدودیتی پیدا نشد)."""
        professor = normalize(str(row.get("استاد", "")))
        days, times = schedule_parts(row.get("زمان‌بندی تشکیل کلاس"))
        exact: set[str] | None = None
        same_day: set[str] | None = None
        for (rule_course, rule_prof, rule_days, rule_times), years in self.restrictions.items():
            if rule_course != course or rule_prof != professor:
                continue
            if times and rule_times:
                # تطبیق باید روی ساعت‌ها باشد؛ وگرنه ارائه‌های دیگر همان استاد
                # در همان روز به‌اشتباه محدود می‌شوند.
                if rule_times == times:
                    exact = (exact or set()) | years
            elif days and rule_days and rule_days == days:
                same_day = (same_day or set()) | years
        return exact or same_day

    @staticmethod
    def _row_years(row) -> set[str]:
        """سال‌های مجاز از ستون «ورودی مجاز به اخذ» (خالی = همه)."""
        raw = str(row.get("ورودی مجاز به اخذ", "")).strip()
        if not raw or "تمامی" in normalize(raw) or "همه" in normalize(raw):
            return set()
        return set(re.findall(r"\b(140[0-9])\b", raw.translate(_DIGITS)))

    @staticmethod
    def _needs_knowledge(query: str) -> bool:
        """آیا سوال به قوانین ورودی‌ها مربوط است؟ (تا فقط وقت لازم در پرامپت بیاید)"""
        nq = normalize(query)
        if re.search(r"\b140[0-9]\b", nq):
            return True
        return any(
            word in nq for word in ("ورودی", "مجاز", "محدودیت", "ظرفیت", "قابل اخذ", "پیش نیاز")
        )

    def eligibility_info(self, query: str) -> dict | None:
        """ساختارمند: آیا درس X برای ورودی Y مجاز است؟ (None اگر سوال این نباشد)"""
        nquery = normalize(query)
        years = sorted(set(re.findall(r"\b(140[0-9])\b", nquery)))
        if not years:
            return None

        # نام درس: بلندترین تطابق از میان دروس ارائه‌شده و دروس قانون‌دار
        candidates: set[str] = set(self.entry_rules)
        if self.courses is not None:
            candidates |= {normalize(n) for n in self.courses.get("نام درس", []) if str(n).strip()}
        best = ""
        for cand in candidates:
            if len(cand) > 3 and cand in nquery and len(cand) > len(best):
                best = cand

        # اگر نام کامل در پرسش نبود، «هسته‌ی نام» را می‌سنجیم: دانشجو معمولاً
        # پیشوندهایی مثل «مقدمه ای بر» یا «اصول» را حذف می‌کند («داده کاوی»
        # در برابر «مقدمه ای بر داده کاوی»).
        if not best:
            q_tokens = set(nquery.split())
            for cand in candidates:
                core = [t for t in cand.split() if t not in COURSE_PREFIX]
                if len(core) < 2 or len(core) < len(cand.split()) - 3:
                    continue
                if all(t in q_tokens for t in core) and len(cand) > len(best):
                    best = cand
        if not best:
            return None

        year = years[0]
        course_rules = sorted(self.entry_rules.get(best, set()))
        rows = self.rows_for_course(best) or self.rows_matching_name(best)

        # knowledge_base می‌گوید این درس «صرفاً برای ورودی‌های X» است؛ پس سال‌های
        # بیرون از آن فهرست اجازه‌ی اخذ ندارند، حتی اگر یک ردیف جدول «همه» باشد.
        allowed = (not course_rules) or (year in course_rules)

        allowed_rows: list = []
        blocked_rows: list = []
        for row in rows:
            rule_years = self._rule_years_for_row(best, row)
            row_years = rule_years if rule_years is not None else self._row_years(row)
            if allowed and (not row_years or year in row_years):
                allowed_rows.append(row)
            else:
                blocked_rows.append(row)

        # سال‌های محدودیت: قانون درس، وگرنه سال‌های خودِ ارائه‌های بسته
        restricted = sorted(
            course_rules
            or {
                year
                for row in blocked_rows
                for year in (self._rule_years_for_row(best, row) or self._row_years(row))
            }
        )

        if allowed and blocked_rows and not allowed_rows:
            # درس در کل آزاد است، ولی برای این ورودی هیچ ارائه‌ای باز نمانده
            allowed = False
            reason = "همه‌ی ارائه‌های این درس برای این ورودی بسته است و ارائه‌ی بازی ثبت نشده."
        elif allowed and blocked_rows:
            labels = []
            for row in allowed_rows[:2]:
                professor = str(row.get("استاد", "")).strip()
                when = short_schedule(row.get("زمان‌بندی تشکیل کلاس"))
                labels.append(f"{professor} ({when})" if when else professor)
            tail = (
                f"بقیه‌ی ارائه‌های این درس ویژه‌ی ورودی {fa_digits('، '.join(restricted))} است."
                if restricted
                else "بقیه‌ی ارائه‌های این درس برای این ورودی باز نیست."
            )
            reason = f"فقط در ارائه‌ی {'، '.join(labels)}؛ {tail}"
        elif allowed:
            if course_rules:
                reason = f"این درس ویژه‌ی ورودی {fa_digits('، '.join(course_rules))} ارائه شده است."
            else:
                reason = (
                    "این درس در فهرست دروس محدودشده نیست و همه‌ی ورودی‌ها می‌توانند آن را اخذ کنند."
                )
        else:
            reason = (
                f"این درس فقط برای ورودی {fa_digits('، '.join(course_rules))} "
                "مجاز است و برای این ورودی باز نیست."
            )

        return {
            "course": best,
            "year": year,
            "restricted_to": course_rules,
            "allowed": allowed,
            "allowed_rows": allowed_rows,
            "blocked_rows": blocked_rows,
            "reason": reason,
        }

    def resolve_course_candidates(self, query: str) -> list[str]:
        """نام‌های رسمی دروسی که پرسش می‌تواند به آن‌ها اشاره کند (کل جدول ارائه).

        از همان تطبیق فازیِ بازیابی دروس استفاده می‌کند: دقیقاً یک نام ⇒ هویت درس
        روشن است؛ بیش از یکی ⇒ مبهم (باید روشن‌سازی شود)؛ صفر ⇒ یافت نشد. این
        کار نمی‌گذارد نام کوتاه («ساختمان داده») بی‌صدا به یک درس تعبیر شود یا
        تعیین حکم مجاز بودنِ درسِ حل‌نشده به مدل واگذار گردد.
        """
        names: list[str] = []
        for row in self.match_courses(self.keywords(query)):
            name = str(row.get("نام درس", "")).strip()
            if name and name not in names:
                names.append(name)
        return names

    def check_eligibility(self, query: str) -> str:
        """اگر سوال «آیا درس X برای ورودی Y مجاز است؟» باشد، پاسخ قطعی را برمی‌گرداند."""
        info = self.eligibility_info(query)
        if not info:
            return ""
        verdict = "مجاز است" if info["allowed"] else "مجاز نیست"
        return (
            f"سوال: آیا «{info['course']}» برای ورودی {fa_digits(info['year'])} مجاز است؟ "
            f"← {verdict} ({info['reason']})"
        )

    def rows_matching_name(self, course_norm: str) -> list:
        """ردیف‌های درسی که نامشان با نام knowledge_base کمی متفاوت نوشته شده."""
        if self.courses is None or not course_norm:
            return []
        tokens = set(course_norm.split())
        need = max(2, len(tokens) - 1)
        scored = []
        for _, row in self.courses.iterrows():
            name_tokens = set(normalize(str(row.get("نام درس", ""))).split())
            overlap = len(tokens & name_tokens)
            if overlap >= need and overlap / max(len(tokens), 1) >= 0.6:
                scored.append((overlap, row))
        scored.sort(key=lambda item: item[0], reverse=True)
        return [row for _, row in scored[:12]]

    def rows_for_course(self, course_norm: str) -> list:
        """ردیف‌های جدول برای یک نام درس (نرمال‌شده)."""
        if self.courses is None or not course_norm:
            return []
        return [
            row
            for _, row in self.courses.iterrows()
            if normalize(str(row.get("نام درس", ""))) == course_norm
        ]

    def _curriculum_snippet(self, kws: list[str]) -> str:
        if not self.curriculum or not kws:
            return ""
        lines = []
        for line in self.curriculum.splitlines():
            nline = normalize(line)
            if nline and any(kw in nline for kw in kws):
                lines.append(line.strip())
        snippet = "\n".join(lines)
        return snippet[:MAX_CURRICULUM_CHARS]

    # ---------- API عمومی (برای fallback بدون مدل)

    @staticmethod
    def normalize(text: str) -> str:
        return normalize(text)

    @staticmethod
    def keywords(text: str) -> list[str]:
        return keywords(text)

    def match_professors(self, kws: list[str]) -> list[tuple[Professor, bool]]:
        profs, named = self._top_professors(kws, MAX_PROFESSOR_BLOCKS)
        return [(p, named) for p in profs]

    def match_courses(self, kws: list[str]) -> list[pd.Series]:
        return self._top_courses(kws, MAX_COURSE_ROWS)

    @staticmethod
    def format_course_row(row: pd.Series) -> str:
        return DataStore._format_course(row)

    def courses_for_professor(self, name: str) -> list[str]:
        """درس‌های این ترم که این استاد ارائه می‌دهد (برای پاسخ بدون مدل)."""
        if self.courses is None:
            return []
        target = normalize(name)
        rows = self.courses[self.courses.get("استاد", "").astype(str).map(normalize) == target]
        if rows.empty:
            # تطابق نسبی (مثلاً بخشی از نام)
            rows = self.courses[
                self.courses.get("استاد", "")
                .astype(str)
                .map(lambda v: target in normalize(v) or normalize(v) in target)
            ]
        return [self._format_course(r).lstrip("- ") for _, r in rows.head(6).iterrows()]

    # ---------- قالب‌بندی

    @staticmethod
    def _units_text(row: pd.Series) -> str:
        """«۳ نظری + ۱ عملی» از ستون‌های رسمی واحد (خالی اگر ثبت نشده)."""
        parts = []
        for column, label in (("تعداد واحد نظری", "نظری"), ("تعداد واحد عملی", "عملی")):
            value = str(row.get(column, "")).strip()
            if value.lower() in ("", "nan", "none"):
                continue
            if value.endswith(".0"):
                value = value[:-2]
            if value not in ("0", ""):
                parts.append(f"{value} {label}")
        return " + ".join(parts)

    @staticmethod
    def _format_course(row: pd.Series) -> str:
        cells = [
            str(row.get("نام درس", "")).strip(),
            f"استاد: {str(row.get('استاد', '')).strip()}",
            str(row.get("زمان‌بندی تشکیل کلاس", "")).strip(),
            f"ورودی مجاز: {str(row.get('ورودی مجاز به اخذ', '')).strip()}",
            f"واحد: {DataStore._units_text(row)}",
            f"پیش‌نیاز: {str(row.get('پیشنیاز درس', '')).strip()}",
            f"ظرفیت: {str(row.get('حداکثر ظرفیت', '')).strip()}",
        ]
        return "- " + " | ".join(c for c in cells if c and not c.endswith(": "))

    def _course_index(self) -> str:
        if self.courses is None:
            return ""
        names = []
        for name in self.courses.get("نام درس", []):
            name = str(name).strip()
            if name and name not in names:
                names.append(name)
        return "، ".join(names)[:MAX_COURSE_INDEX_CHARS]

    # ---------- API عمومی

    def build_context(self, query: str) -> tuple[str, dict]:
        """متن زمینه‌ی متناسب با سوال کاربر + آمار مصرف را برمی‌گرداند."""
        kws = keywords(query)
        prof_limit = MAX_PROFESSOR_BLOCKS
        course_limit = MAX_COURSE_ROWS

        profs, prof_named = self._top_professors(kws, prof_limit)
        courses = self._top_courses(kws, course_limit)
        # اگر سوال درباره‌ی «مجاز بودن/زمان درس» است و اسم استادی نیامده،
        # نظرات استادان فقط بودجه‌ی زمینه را می‌خورد؛ حذفشان می‌کنیم.
        if profs and not prof_named and courses:
            profs = []
        curriculum = self._curriculum_snippet(kws)

        sections: list[tuple[str, str]] = []

        # قوانین ورودی‌ها فقط وقتی مربوط است که سوال درباره‌ی مجاز بودن/ورودی باشد؛
        # در سوال «استادشناسی» فقط نویز و مصرف توکن است.
        if self.knowledge and self._needs_knowledge(query):
            sections.append(("قوانین ورودی‌ها و مجاز بودن دروس", self.knowledge))

        verdict = self.check_eligibility(query)
        if verdict:
            sections.insert(
                0, ("پاسخ قطعی بررسی خودکار (این خط درست است، از آن استفاده کن)", verdict)
            )

        if courses:
            rows = "\n".join(self._format_course(r) for r in courses)
            sections.append(("دروس مرتبط با سوال (از جدول ارائه دروس این ترم)", rows))
        else:
            index = self._course_index()
            if index:
                sections.append(("فهرست دروس ارائه‌شده این ترم", index))

        if profs:
            blocks = []
            for p in profs:
                ordered = prioritize_comments(p.comments) or [p.body]
                body = "\n".join(ordered)
                if len(body) > MAX_PROF_BLOCK_CHARS:
                    body = body[:MAX_PROF_BLOCK_CHARS].rstrip() + " ..."
                note = ""
                if not p.comments:
                    note = (
                        "\n(در آرشیو فقط سوال/لینک درباره‌ی این استاد بوده و "
                        "ارزیابی واقعی دانشجویی ثبت نشده است.)"
                    )
                blocks.append(f"«{p.name}» (تعداد نظر مفید: {len(p.comments)}):\n{body}{note}")
            sections.append(("نظرات دانشجویان درباره استاد(های) سوال", "\n\n".join(blocks)))

        if curriculum:
            sections.append(("بخش مرتبط از چارت درسی", curriculum))

        # --- رعایت بودجه: اولویت حذف از کم‌اهمیت‌ترین بخش
        def render(secs: list[tuple[str, str]]) -> str:
            return "\n\n".join(f"### {title}\n{body}" for title, body in secs)

        while len(render(sections)) > MAX_CONTEXT_CHARS and sections:
            titles = [t for t, _ in sections]
            if "بخش مرتبط از چارت درسی" in titles:
                sections.pop(titles.index("بخش مرتبط از چارت درسی"))
            elif len(sections) and titles[-1] not in ("قوانین ورودی‌ها و مجاز بودن دروس",):
                sections.pop()
            else:
                break

        context = render(sections)
        if len(context) > MAX_CONTEXT_CHARS:
            context = context[:MAX_CONTEXT_CHARS] + "\n... (بریده شد)"

        stats = {
            "verdict": verdict,
            "keywords": kws,
            "professors": {p.name: len(p.comments) for p in profs},
            "courses": len(courses),
            "has_curriculum": bool(curriculum),
            "chars": len(context),
            "tokens": estimate_tokens(context),
        }
        return context, stats


if __name__ == "__main__":  # اجرای مستقیم برای بررسی سریع اندازه‌ی زمینه
    store = DataStore(".")
    for line in store.log:
        print(line)
    for q in [
        "بهینه سازی خطی برای ورودی ۱۴۰۳ مجازه؟",
        "استاد ایزدیخواه چطوره؟",
        "ساختمان داده و الگوریتم ها با همامی",
        "سلام",
    ]:
        ctx, st = store.build_context(q)
        print(
            f"\n--- سوال: {q}\n    {st['chars']} کاراکتر / ~{st['tokens']} توکن | "
            f"استادها: {st['professors']} | درس‌ها: {st['courses']}"
        )
