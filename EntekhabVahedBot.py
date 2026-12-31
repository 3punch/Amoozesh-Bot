"""
ربات دستیار انتخاب واحد — دو حالت پاسخ.

۱) حالت سریع (پیش‌فرض): پاسخ از داده ساخته می‌شود، زیر یک ثانیه. مدل صدا زده نمی‌شود.
۲) حالت تحلیل بدون سانسور: کاربر با دکمه‌ی زیر پاسخ سریع (یا با /deep) از مدل
   محلی Heretic می‌خواهد متن کامل نظرها را بخواند و خودش تحلیل کند.

هیچ API key ای لازم نیست؛ مدل با Ollama روی همان ماشین اجرا می‌شود.

اجرا:
    ollama serve                     # فقط برای حالت مدل
    ollama pull hf.co/igorls/gemma-4-12B-it-heretic-GGUF:Q4_K_M
    TELEGRAM_BOT_TOKEN=... python EntekhabVahedBot.py
"""

import asyncio
import io
import logging
import os
import secrets
import sys
import threading
import time
from pathlib import Path

import api_llm
import deep
import fallback
import llm
import memes
import quota
import reactions
from prompts import FALLBACK_MESSAGE, GREETING
from retrieval import DataStore
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    KeyboardButton,
    ReplyKeyboardMarkup,
    Update,
)
from telegram.constants import ChatAction
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# خروجی UTF-8 بدون از دست رفتن بافر (مهم در ویندوز و لاگ‌های Actions)
try:
    sys.stdout.reconfigure(encoding="utf-8", line_buffering=True)
except (AttributeError, ValueError):  # pragma: no cover
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", line_buffering=True)

TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN")
MAX_MESSAGE_LEN = 4000
# چند دقیقه ربات بماند؛ صفر = اجرا تا وقتی متوقف شود (مفید برای اجرای دستی/محلی)
RUN_DURATION_MINUTES = float(os.getenv("RUN_DURATION_MINUTES", "0") or 0)
# آیا جمع‌بندی زبانی مدل خودکار به همه‌ی پاسخ‌ها ضمیمه شود؟
# "0" (پیش‌فرض) = پاسخ فوری از داده‌های قطعی، بدون صدا زدن مدل و بدون Ollama.
# "1" = یک جمع‌بندی کوتاه مدل هم اضافه می‌شود (روی CPU کند است).
MODEL_SUMMARY = os.getenv("MODEL_SUMMARY", "0") == "1"
# حالت «تحلیل با مدل» به‌صورت انتخابی: دکمه‌ی زیر پاسخ یا دستور /deep
DEEP_ENABLED = os.getenv("DEEP_MODE", "1") == "1"
# آیا مدل واقعاً در دسترس است؟ (در on_startup بررسی می‌شود)
MODEL_READY = False
# پیام‌هایی که در زمان خاموشی ربات در صف تلگرام مانده‌اند دور ریخته نمی‌شوند
# (drop_pending_updates=False)؛ ربات تازه‌بالاآمده آن‌ها را می‌گیرد و پاسخ می‌دهد.
# فقط پیام خیلی قدیمی (که کاربر دیگر منتظر پاسخش نیست) با متن جایگزین جواب می‌گیرد.
DROP_PENDING = os.getenv("DROP_PENDING_UPDATES", "0") == "1"
REPLACEMENT_TEXT = os.getenv(
    "REPLACEMENT_TEXT",
    "پیامت رسید 🙏 ربات لحظه‌ای تازه راه‌اندازی شد و پیام‌های صف را تازه می‌گیرد. "
    "لطفاً پرسش را یک بار دیگر بفرست تا همان موقع جواب بدهم.",
)
REPLACEMENT_AFTER_SECONDS = int(os.getenv("REPLACEMENT_AFTER_SECONDS", "600") or 600)
PENDING_BASELINE: int | None = None  # آخرین update_id دیده‌شده پیش از شروع polling
BASELINE_PENDING_THRESHOLD = int(os.getenv("BASELINE_PENDING_THRESHOLD", "20") or 20)

DEEP_BUTTON = "🔓 تحلیل بدون سانسور"
UNCENSORED_MENU_BUTTON = "🔓 تحلیل بدون سانسور"
UNCENSORED_CANCEL_BUTTON = "✖️ لغو"
UNCENSORED_WAIT_KEY = "uncensored_question_started_at"
UNCENSORED_WAIT_TTL = 10 * 60
API_BUTTON = "⚡ تحلیل با API"
PENDING_TTL = 30 * 60  # دکمه‌ی هر پاسخ نیم ساعت معتبر است
PENDING_MAX = 400  # سقف دکمه‌های فعال (جلوگیری از رشد حافظه)
PENDING: dict[str, dict] = {}  # توکن کوتاه ⇒ {query, user, ts}


def remember_query(query: str, user_id: int | None = None) -> str:
    """پرسش را برای دکمه‌ی تحلیل مدل نگه می‌دارد و یک توکن کوتاه برمی‌گرداند."""
    now = time.time()
    for token, entry in list(PENDING.items()):
        if now - entry["ts"] > PENDING_TTL:
            PENDING.pop(token, None)
    while len(PENDING) >= PENDING_MAX:
        PENDING.pop(next(iter(PENDING)))
    token = secrets.token_hex(4)
    PENDING[token] = {"query": query, "user": user_id, "ts": now}
    return token


def recall_query(token: str, user_id: int | None = None) -> dict | None:
    """توکن را فقط برای مالک پرسش یک‌بار مصرف می‌کند.

    کلیک‌کننده‌ی دیگری نباید بتواند سهمیه‌ی خودش را با دکمه‌ی کاربر دیگر
    مصرف کند؛ تلاش نامعتبر، توکن معتبر مالک را هم نمی‌سوزاند.
    """
    entry = PENDING.get(token)
    if entry is None:
        return None
    if time.time() - entry["ts"] > PENDING_TTL:
        PENDING.pop(token, None)
        return None
    owner_id = entry.get("user")
    if owner_id is not None and owner_id != user_id:
        return None
    return PENDING.pop(token)


logging.basicConfig(format="%(asctime)s - %(levelname)s - %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("amoozeshbot")

STORE = DataStore(".")
for _line in STORE.log:
    log.info(_line)

# سهمیه‌ی روزانه: ۳ تحلیل محلی و ۱ تحلیل API برای هر کاربر
QUOTA = quota.create_store()


def _hard_cut(line: str, limit: int) -> tuple[str, str]:
    """برش یک خط بلند روی مرز واژه (فاصله یا نیم‌فاصله) تا کلمه نصف نشود."""
    head = line[:limit]
    cut = max(head.rfind(" "), head.rfind("\u200c"), head.rfind("\u00a0"))
    # اگر مرز خیلی عقب افتاد، برش کاراکتری بهتر از تکه‌ی خیلی کوتاه است.
    if cut < limit // 2:
        return head, line[limit:]
    return line[: cut + 1], line[cut + 1 :]


def split_message(text: str, limit: int = MAX_MESSAGE_LEN) -> list[str]:
    """متن بلند را به تکه‌های مجاز تلگرام می‌شکند (اول روی خط، بعد روی واژه).

    ظرفیت هر تکه کامل استفاده می‌شود؛ پیش‌تر اگر خط بعدی دقیقاً در ادامه‌ی
    تکه‌ی پر جا می‌شد، تکه‌ی تازه باز می‌شد و ظرفیت هدر می‌رفت.
    """
    text = text.strip()
    if len(text) <= limit:
        return [text] if text else []
    chunks, current = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:
            if current:
                # هنوز جا هست: بخشی از خط بلند را کنار خط فعلی بگذار.
                room = limit - len(current)
                if room > limit // 2:
                    piece, line = _hard_cut(line, room)
                    current += piece
                chunks.append(current)
                current = ""
            else:
                piece, line = _hard_cut(line, limit)
                chunks.append(piece)
        if len(current) + len(line) > limit:
            chunks.append(current)
            current = line
        else:
            current += line
    if current.strip():
        chunks.append(current)
    return [c.strip() for c in chunks if c.strip()]


async def send_long(message, text: str, reply_markup=None) -> None:
    """ارسال پاسخ، با شکستن به تکه‌های ۴۰۹۶ کاراکتری (دکمه روی تکه‌ی آخر)."""
    chunks = split_message(text)
    for i, chunk in enumerate(chunks):
        last = i == len(chunks) - 1
        await message.reply_text(chunk, reply_markup=reply_markup if last else None)


async def _reply_safely(message, text: str, reply_markup=None) -> None:
    """ارسال پاسخ؛ خطای تلگرام نباید هندلر را با استثنای دوم بشکند.

    وقتی متن طولانی/نامعتبر رد می‌شود، بدون یادداشت و دکمه دوباره تلاش
    می‌کنیم و در نهایت یک پیام کوتاه می‌فرستیم تا کاربر بی‌پاسخ نماند.
    """
    try:
        await send_long(message, text, reply_markup=reply_markup)
        return
    except (BadRequest, TelegramError) as exc:
        log.warning("ارسال پاسخ ناموفق: %s", exc)

    if reply_markup is not None:
        try:
            await send_long(message, text)
            return
        except (BadRequest, TelegramError) as exc:
            log.warning("ارسال بدون دکمه هم ناموفق بود: %s", exc)

    try:
        await message.reply_text(FALLBACK_MESSAGE)
    except TelegramError:
        log.exception("ارسال پیام جایگزین هم ناموفق بود.")


async def _react_to_message(message, bot, emoji: str | None) -> bool:
    """روی پیام پرسش واکنش می‌زند؛ نبود مجوز/API هرگز پاسخ اصلی را متوقف نمی‌کند.

    دلیل شکست با سطح WARNING لاگ می‌شود تا در گزارش اجرا معلوم باشد چرا کاربر
    واکنشی نمی‌بیند (مثلاً «REACTION_INVALID» یا نبود دسترسی برای ربات).
    """
    if not emoji:
        return False
    setter = getattr(bot, "set_message_reaction", None)
    message_id = getattr(message, "message_id", None)
    chat_id = getattr(message, "chat_id", None)
    if chat_id is None:
        chat_id = getattr(getattr(message, "chat", None), "id", None)
    if not callable(setter):
        log.warning("واکنش ثبت نشد: متد set_message_reaction روی ربات موجود نیست.")
        return False
    if chat_id is None or message_id is None:
        log.warning(
            "واکنش ثبت نشد: شناسه‌ی چت/پیام خالی است (chat_id=%s، message_id=%s).",
            chat_id,
            message_id,
        )
        return False
    try:
        ok = await setter(chat_id=chat_id, message_id=message_id, reaction=[emoji])
    except Exception as exc:
        # واکنش جنبه‌ی تزئینی دارد؛ هیچ خطایی نباید پاسخ اصلی را به fallback ببرد.
        log.warning("واکنش تلگرام «%s» ثبت نشد: %s", emoji, exc)
        return False
    if ok:
        log.info("واکنش «%s» روی پیام %s ثبت شد.", emoji, message_id)
    else:
        log.warning("تلگرام واکنش «%s» را نپذیرفت (پاسخ خالی).", emoji)
    return bool(ok)


async def _send_meme(message, query: str, emoji: str | None) -> None:
    """میم فارسیِ مرتبط را بعد از پاسخ می‌فرستد؛ خطا پاسخ اصلی را خراب نمی‌کند."""
    if not emoji:
        return
    try:
        meme = await asyncio.to_thread(memes.meme_for_query, query, emoji)
    except Exception as exc:
        log.warning("انتخاب میم ناموفق بود: %s", exc)
        return
    if meme is None:
        return
    try:
        await message.reply_photo(photo=meme.image, caption=meme.caption)
        log.info("میم مرتبط فرستاده شد: %s", meme.url)
    except Exception as exc:
        log.warning("ارسال میم ناموفق بود: %s", exc)


def is_replacement_update(update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """پیامی که در زمان خاموشی مانده و حالا تازه تحویل شده؟

    Baseline هنگام شروع مشخص می‌شود: هر آپدیتی با شناسه‌ی کمتر از آن، پیش از
    بالا آمدن این نمونه در صف تلگرام منتظر بوده است. اگر پیام بیش از
    REPLACEMENT_AFTER_SECONDS عمر داشته باشد، کاربر دیگر آن را دور پاسخ تازه
    نمی‌بیند؛ به‌جایش متن جایگزین می‌گیرد و خودش دوباره می‌فرستد.
    """
    update_id = getattr(update, "update_id", None)
    if update_id is None:
        return False
    if PENDING_BASELINE is not None and update_id >= PENDING_BASELINE:
        return False
    msg = getattr(update, "message", None)
    date = getattr(msg, "date", None) if msg is not None else None
    if date is None:
        return False
    try:
        age = time.time() - date.timestamp()
    except (AttributeError, OSError, OverflowError, ValueError):
        return False
    return age >= REPLACEMENT_AFTER_SECONDS


async def _maybe_replacement(update, context) -> bool:
    """اگر پیام کهنه‌ی صف است، متن جایگزین بفرست و True برگردان."""
    if not is_replacement_update(update, context):
        return False
    log.info(
        "پیام کهنه‌ی صف (update_id=%s) با متن جایگزین پاسخ داده شد.",
        getattr(update, "update_id", ""),
    )
    await _reply_safely(update.message, REPLACEMENT_TEXT)
    return True


async def on_error(update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """هیچ خطای هندلری کاربر را بی‌پاسخ نمی‌گذارد.

    خطا ثبت می‌شود و یک پیام کوتاه جایگزین به همان چت می‌رسد؛ خود هندلر خطا
    هم هرگز استثنا پرتاب نمی‌کند تا polling از کار نیفتد.
    """
    try:
        error = getattr(context, "error", None)
        log.error("خطای پردازش پیام: %s", error, exc_info=error)
        target = None
        if update is not None:
            target = getattr(update, "effective_message", None) or getattr(update, "message", None)
            callback = getattr(update, "callback_query", None)
            if target is None and callback is not None:
                target = getattr(callback, "message", None)
        if target is not None:
            await _reply_safely(target, FALLBACK_MESSAGE)
    except Exception:  # خطای خطایاب نباید ربات را بخوابد
        log.exception("ارسال پاسخ جایگزین هنگام خطا هم ناموفق بود.")


def _looks_useful(text: str) -> bool:
    """جمع‌بندی مدل ارزش نمایش دارد؟ (خالی، خیلی کوتاه یا فقط تکرار سوال نه)"""
    clean = text.strip()
    if len(clean) < 25:
        return False
    if "در اطلاعات موجود نیست" in clean and len(clean) < 70:
        return False
    return True


def is_addressed_to_bot(update: Update, context: ContextTypes.DEFAULT_TYPE) -> bool:
    """در گروه فقط وقتی جواب می‌دهیم که ریپلای به ربات یا منشن باشد."""
    msg = update.message
    if msg.chat.type not in ("group", "supergroup"):
        return True
    if msg.reply_to_message and msg.reply_to_message.from_user:
        if msg.reply_to_message.from_user.id == context.bot.id:
            return True
    username = context.bot.username
    return bool(username and f"@{username}" in (msg.text or ""))


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message and await _maybe_replacement(update, context):
        return
    text = GREETING
    keyboard = quick_action_keyboard(getattr(update.message.chat, "type", None))
    if keyboard:
        text += "\n\n🔓 از دکمه‌ی پایین چت هم می‌تونی هر سؤال تازه‌ای را مستقیم برای تحلیل بفرستی."
    await _reply_safely(update.message, text, reply_markup=keyboard)


def can_offer_deep() -> bool:
    """دکمه‌ی تحلیل مدل فقط وقتی معنا دارد که مدل واقعاً در دسترس باشد."""
    return DEEP_ENABLED and MODEL_READY and not MODEL_SUMMARY


def can_offer_api() -> bool:
    """دکمه‌ی API فقط وقتی کلید تنظیم شده باشد."""
    return api_llm.enabled()


def quick_action_keyboard(chat_type: str | None = None) -> ReplyKeyboardMarkup | None:
    """منوی ثابت پایین گفت‌وگوی خصوصی؛ فقط وقتی مدل واقعاً آماده است."""
    if (chat_type is not None and chat_type != "private") or not can_offer_deep():
        return None
    return ReplyKeyboardMarkup(
        [[KeyboardButton(UNCENSORED_MENU_BUTTON)], [KeyboardButton(UNCENSORED_CANCEL_BUTTON)]],
        resize_keyboard=True,
        is_persistent=True,
        input_field_placeholder="سؤال استاد یا درس را بنویس…",
    )


def quota_line(user_id) -> str:
    """«🧠 ۳ از ۳ · ⚡ ۱ از ۱» برای فوتر پاسخ (فقط حالت‌های در دسترس)."""
    parts = [
        f"🧠 {fallback._fa(QUOTA.remaining(user_id, 'deep'))}"
        f" از {fallback._fa(QUOTA.limit('deep'))}"
    ]
    if can_offer_api() or QUOTA.remaining(user_id, "api") < QUOTA.limit("api"):
        parts.append(
            f"⚡ {fallback._fa(QUOTA.remaining(user_id, 'api'))}"
            f" از {fallback._fa(QUOTA.limit('api'))}"
        )
    return " · ".join(parts)


def quota_exhausted_text(user_id, kind: str) -> str:
    """پیام روشن وقتی سهمیه‌ی امروز تمام شده است."""
    label = quota.KIND_LABEL.get(kind, kind)
    limit = QUOTA.limit(kind)
    lines = [
        f"⏳ سهمیه‌ی امروزت برای «{label}» تمام شده است "
        f"({fallback._fa(limit)} از {fallback._fa(limit)}).",
        f"این سهمیه {quota.reset_text()} باز می‌شود.",
    ]
    other = "api" if kind == "deep" else "deep"
    # در حالت کاملاً محلی نباید کاربر را به API ناموجود ارجاع بدهیم.
    if other == "api" and not can_offer_api():
        return "\n".join(lines)
    left = QUOTA.remaining(user_id, other)
    if left > 0:
        lines.append(
            f"ولی «{quota.KIND_LABEL[other]}» هنوز {fallback._fa(left)} بار مانده؛ "
            "از همان دکمه استفاده کن."
        )
    return "\n".join(lines)


def deep_keyboard(query: str, user_id: int | None = None) -> InlineKeyboardMarkup | None:
    """دکمه‌های تحلیل بدون سانسورِ محلی (۳ بار) و API ابریِ جدا (۱ بار)."""
    if not query.strip():
        return None
    rows: list[list[InlineKeyboardButton]] = []

    if can_offer_deep():
        token = remember_query(query, user_id)
        left = QUOTA.remaining(user_id, "deep")
        label = f"{DEEP_BUTTON} · {fallback._fa(left)} از {fallback._fa(QUOTA.limit('deep'))} امروز"
        rows.append([InlineKeyboardButton(label, callback_data=f"deep:{token}")])

    if can_offer_api():
        token = remember_query(query, user_id)
        left = QUOTA.remaining(user_id, "api")
        label = f"{API_BUTTON} · {fallback._fa(left)} از {fallback._fa(QUOTA.limit('api'))} امروز"
        rows.append([InlineKeyboardButton(label, callback_data=f"api:{token}")])

    return InlineKeyboardMarkup(rows) if rows else None


def base_summary(store, query: str) -> str:
    """یک خط داده‌ی پایه که تحلیل مدل روی آن سوار است (برای شفافیت)."""
    parts: list[str] = []
    for name in deep._names_in_query(store, query):
        profile = fallback.professor_profile(store, name) or {}
        parts.append(
            f"{name}: {fallback._fa(profile.get('positive', 0))} مثبت / "
            f"{fallback._fa(profile.get('negative', 0))} منفی از "
            f"{fallback._fa(profile.get('comments', 0))} پیام"
        )
    if not parts:
        facts = fallback.answer(store, query)
        if facts:
            first = facts.strip().splitlines()[0]
            parts.append(first.lstrip("🎯 ").strip())
    return " · ".join(parts)


def data_verdict(facts: str) -> str:
    """خط «🎯 نتیجه/حکم» پاسخ قطعی، برای نمایش کنار تحلیل مدل."""
    for line in (facts or "").splitlines():
        if line.startswith("🎯"):
            return line.strip().lstrip("🎯").strip()
    return ""


def compose_auto_text(store, query: str, result: dict) -> str:
    """پاسخ پیش‌فرض مبتنی بر مدل + ادعاهای مستند؛ رد شدن ⇒ رشتهٔ خالی (پشتیبان قطعی)."""
    if not result.get("ok") or not (result.get("text") or "").strip():
        log.warning("تحلیل خودکار مدل رد شد: %s", result.get("reason"))
        return ""
    facts = fallback.answer(store, query) or ""
    summary = base_summary(store, query)
    lines = ["🤖 پاسخ تحلیلی (مدل محلی + نظرات مستند):", "", result["text"].strip()]
    if summary:
        lines.extend(["", f"📊 داده‌ی پایه: {summary}"])
    verdict = data_verdict(facts)
    if verdict:
        # حکم محاسبه‌شده از جدول/قوانین هرگز جایگزین قضاوت مدل نمی‌شود، بلکه مکمل آن است
        lines.append(f"🎯 حکم داده (بدون مدل): {verdict}")
    return "\n".join(lines)


def compose_deep_text(store, query: str, result: dict, user_id=None) -> str:
    """متن نهایی پیام حالت مدل: تحلیل مدل یا شفاف‌سازی شکست + پاسخ قطعی."""
    facts = fallback.answer(store, query) or ""
    summary = base_summary(store, query)
    provider = result.get("provider", "local")
    kind = "api" if provider == "api" else "deep"
    icon = "⚡ تحلیل با API" if provider == "api" else "🔓 تحلیل بدون سانسور"

    if result.get("ok"):
        lines = [f"{icon} ({result.get('model', deep.provider_label(provider))})", ""]
        lines.append(result["text"].strip())
        if summary:
            lines.append("")
            lines.append(f"📊 داده‌ی پایه: {summary}")
        verdict = data_verdict(facts)
        if verdict:
            # مدل ممکن است اشتباه قضاوت کند؛ حکم محاسبه‌شده از داده همیشه دیده شود
            lines.append(f"🎯 حکم داده (بدون مدل): {verdict}")
        if user_id is not None:
            lines.append("")
            lines.append(f"🎟 سهمیه‌ی امروز: {quota_line(user_id)}")
        return "\n".join(lines)

    # شکست: صادقانه بگو چرا، و همان پاسخ معتبر داده را نگه دار.
    # فقط «مدل در دسترس نبود» خطای زیرساخت است و سهمیه برمی‌گردد؛ تحلیلی که
    # مدل واقعاً ساخته ولی اعتبارسنجی ردش کرده سهمیه را مصرف می‌کند. پیام
    # باید همین را بگوید، نه اینکه همیشه ادعای برگشت سهمیه کند.
    reason = (result.get("reason") or "دلیل نامشخص").strip().rstrip(".").strip()
    if result.get("model_failed"):
        head = f"⚠️ مدل در دسترس نبود ({reason})."
        if user_id is not None:
            QUOTA.refund(user_id, kind)
            log.info("سهمیه‌ی %s برای کاربر %s برگشت داده شد (مدل در دسترس نبود).", kind, user_id)
        refunded = True
    else:
        if result.get("text"):
            head = f"⚠️ تحلیل مدل با داده هم‌خوان نبود و نمایش داده نشد ({reason})."
        else:
            head = f"⚠️ مدل تحلیل قابل استنادی نداد ({reason})."
        refunded = False
    if user_id is not None:
        note = "سهمیه‌ی این درخواست برگشت داده شد" if refunded else "این درخواست از سهمیه کم شد"
        head = f"{head}\n🎟 سهمیه‌ی امروز: {quota_line(user_id)} ({note})"
    if facts:
        return f"{head}\nهمان پاسخ داده معتبر است:\n\n{facts}"
    return head


# Ollama روی رانر فقط یک درخواست را هم‌زمان پردازش می‌کند؛ اگر دو نفر دکمه را
# بزنند، درخواست دوم صف می‌شود نه اینکه هر دو کشته شوند یا همدیگر را کند کنند.
DEEP_RUN_LOCK = threading.Lock()

# تحلیل‌های در جریان؛ auto_stop قبل از خاموش کردن نمونه منتظرشان می‌ماند،
# وگرنه کاربری که نزدیک پایان زمان اجرا دکمه را زده، پاسخش را از دست می‌دهد
# در حالی که سهمیه‌اش هم کم شده است.
ACTIVE_ANALYSES = 0
ACTIVE_ANALYSES_LOCK = threading.Lock()
SHUTDOWN_GRACE_SECONDS = float(os.getenv("SHUTDOWN_GRACE_SECONDS", "600") or 600)


def _analyze_serialized(store, query: str, provider: str) -> dict:
    global ACTIVE_ANALYSES
    with ACTIVE_ANALYSES_LOCK:
        ACTIVE_ANALYSES += 1
    try:
        with DEEP_RUN_LOCK:
            return deep.analyze(store, query, provider=provider)
    finally:
        with ACTIVE_ANALYSES_LOCK:
            ACTIVE_ANALYSES -= 1


async def run_deep(store, query: str, provider: str = "local", user_id=None) -> str:
    """اجرای تحلیل مدل (در thread جدا و یکی‌یکی، چون چند دقیقه طول می‌کشد).

    سهمیه پیش از اجرا کم می‌شود و اگر خطا از سمت زیرساخت بود برمی‌گردد؛
    تحلیلِ ردشده به‌خاطر اعتبارسنجی، سهمیه را مصرف می‌کند (مدل واقعاً اجرا شده).
    """
    kind = "api" if provider == "api" else "deep"
    if user_id is not None and not QUOTA.consume(user_id, kind):
        return quota_exhausted_text(user_id, kind)

    try:
        result = await asyncio.to_thread(_analyze_serialized, store, query, provider)
    except Exception:
        if user_id is not None:
            QUOTA.refund(user_id, kind)
        log.exception("تحلیل %s برای کاربر %s با خطای زیرساخت متوقف شد.", kind, user_id)
        return "⚠️ سرویس تحلیل موقتاً در دسترس نیست؛ سهمیه‌ی این درخواست برگردانده شد. کمی بعد دوباره تلاش کن."

    log.info(
        "حالت %s: %s | ok=%s | دلیل=%s | %.1f ثانیه | زمینه %s کاراکتر | کاربر %s",
        provider,
        query[:50],
        result.get("ok"),
        result.get("reason"),
        result.get("elapsed", 0),
        result.get("meta", {}).get("chars"),
        user_id,
    )
    return compose_deep_text(store, query, result, user_id=user_id)


async def _edit_or_split(query, text: str) -> None:
    """ویرایش پیام؛ اگر بلندتر از سقف تلگرام بود، ادامه را جدا می‌فرستد."""
    chunks = split_message(text) or ["متأسفم، پاسخی آماده نشد."]
    try:
        await query.edit_message_text(chunks[0])
    except BadRequest as exc:
        log.warning("ویرایش پیام ناموفق: %s", exc)
        if query.message is not None:
            await query.message.reply_text(chunks[0])
    for chunk in chunks[1:]:
        if query.message is not None:
            await query.message.reply_text(chunk)


PROGRESS_TEXT = {
    "deep": (
        "🔓 در حال تحلیل متن کامل با مدل محلی «{model}»…\n"
        "این کار ممکن است چند دقیقه طول بکشد. لازم نیست کاری کنی؛ "
        "نتیجه همین‌جا جایگزین می‌شود."
    ),
    "api": ("⚡ در حال تحلیل با API «{model}»…\nمعمولاً کمتر از ۳۰ ثانیه طول می‌کشد."),
}


async def _on_deep_button(update: Update, kind: str) -> None:
    """دکمه‌ی تحلیل (مدل محلی یا API) زیر پاسخ سریع."""
    callback = update.callback_query
    if callback is None:
        return
    await callback.answer()

    user_id = getattr(getattr(callback, "from_user", None), "id", None)
    token = (callback.data or "").split(":", 1)[-1]
    entry = recall_query(token, user_id)
    if entry is None:
        await _edit_or_split(
            callback,
            "⌛️ این دکمه منقضی شده یا برای کاربر دیگری است؛ لطفاً پرسش را دوباره بفرست.",
        )
        return

    if user_id is not None and QUOTA.remaining(user_id, kind) <= 0:
        await _edit_or_split(callback, quota_exhausted_text(user_id, kind))
        return

    await _edit_or_split(callback, PROGRESS_TEXT[kind].format(model=deep.provider_label(kind)))
    text = await run_deep(STORE, entry["query"], provider=kind, user_id=user_id)
    await _edit_or_split(callback, text)


async def deep_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """دکمه‌ی «تحلیل مدل» (Ollama)."""
    await _on_deep_button(update, "deep")


async def api_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """دکمه‌ی «تحلیل با API» (سرویس ابری)."""
    await _on_deep_button(update, "api")


async def _deep_command(update: Update, context: ContextTypes.DEFAULT_TYPE, kind: str) -> None:
    if not update.message:
        return
    if not is_addressed_to_bot(update, context):
        return
    if await _maybe_replacement(update, context):
        return
    try:
        await _deep_command_inner(update, context, kind)
    except Exception:
        log.exception("خطای پیش‌بینی‌نشده در دستور تحلیل؛ پیام جایگزین فرستاده شد.")
        try:
            await _reply_safely(update.message, FALLBACK_MESSAGE)
        except Exception:
            log.exception("ارسال پیام جایگزین هم ناموفق بود.")


async def _deep_command_inner(
    update: Update,
    context: ContextTypes.DEFAULT_TYPE,
    kind: str,
    question_override: str | None = None,
) -> None:
    command = "/deep" if kind == "deep" else "/api"
    question = question_override or " ".join(context.args or []).strip()
    if not question:
        await update.message.reply_text(
            f"متن پرسش را بعد از دستور بنویس؛ مثال:\n{command} غلامیان یا تهرانیان؟"
        )
        return

    user_id = getattr(getattr(update.message, "from_user", None), "id", None)

    if kind == "api" and not can_offer_api():
        facts = fallback.answer(STORE, question) or ""
        note = "⚠️ حالت API تنظیم نشده است (کلید API در Secrets نیست).\nپاسخ فوری از داده:\n\n"
        await _reply_safely(update.message, note + (facts or GREETING))
        return

    if kind == "deep" and not MODEL_READY:
        facts = fallback.answer(STORE, question) or ""
        note = "⚠️ مدل محلیِ تحلیل بدون سانسور روی این اجرا در دسترس نیست.\nپاسخ فوری از داده:\n\n"
        await _reply_safely(update.message, note + (facts or GREETING))
        return

    if user_id is not None and QUOTA.remaining(user_id, kind) <= 0:
        await _reply_safely(update.message, quota_exhausted_text(user_id, kind))
        return

    try:
        placeholder = await update.message.reply_text(
            PROGRESS_TEXT[kind].format(model=deep.provider_label(kind))
        )
    except (BadRequest, TelegramError) as exc:
        log.warning("ارسال پیام پیشرفت ناموفق: %s", exc)
        placeholder = None
    text = await run_deep(STORE, question, provider=kind, user_id=user_id)
    if placeholder is None:
        await _reply_safely(update.message, text)
        return
    chunks = split_message(text) or [FALLBACK_MESSAGE]
    try:
        await placeholder.edit_text(chunks[0])
        for chunk in chunks[1:]:
            await update.message.reply_text(chunk)
    except (BadRequest, TelegramError) as exc:
        log.warning("ویرایش پیام ناموفق: %s", exc)
        await _reply_safely(update.message, text)


async def deep_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/deep <سوال> — تحلیل با مدل محلی."""
    await _deep_command(update, context, "deep")


async def api_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/api <سوال> — تحلیل با سرویس ابری."""
    await _deep_command(update, context, "api")


async def handle_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.message.text:
        return
    if not is_addressed_to_bot(update, context):
        return
    if await _maybe_replacement(update, context):
        return
    try:
        await _handle_message_inner(update, context)
    except Exception:
        # هیچ خطای داخل هندلر کاربر را بی‌پاسخ نمی‌گذارد؛ جایگزین قبلی پاک و پیام Fallback می‌رود.
        log.exception("خطای پیش‌بینی‌نشده در پردازش پیام؛ پیام جایگزین فرستاده شد.")
        try:
            await _reply_safely(update.message, FALLBACK_MESSAGE)
        except Exception:
            log.exception("ارسال پیام جایگزین هم ناموفق بود.")


async def _handle_message_inner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_text = update.message.text.strip()
    # حذف منشن ربات از متن سوال، تا در جست‌وجوی کلیدواژه‌ای نویز نسازد
    if context.bot.username:
        user_text = user_text.replace(f"@{context.bot.username}", " ").strip()
    if not user_text:
        return

    user_data = getattr(context, "user_data", None)
    waiting_since = user_data.get(UNCENSORED_WAIT_KEY) if isinstance(user_data, dict) else None
    if waiting_since and time.time() - waiting_since > UNCENSORED_WAIT_TTL:
        user_data.pop(UNCENSORED_WAIT_KEY, None)
        waiting_since = None

    if user_text == UNCENSORED_CANCEL_BUTTON:
        if isinstance(user_data, dict):
            user_data.pop(UNCENSORED_WAIT_KEY, None)
        await _reply_safely(
            update.message, "باشه، لغو شد. هر وقت خواستی از دکمه‌ی تحلیل استفاده کن."
        )
        return

    if user_text == UNCENSORED_MENU_BUTTON:
        if not can_offer_deep():
            await _reply_safely(
                update.message,
                "مدل تحلیل فعلاً آماده نیست؛ پاسخ‌های سریع داده‌محور همچنان کار می‌کنند.",
            )
            return
        if isinstance(user_data, dict):
            user_data[UNCENSORED_WAIT_KEY] = time.time()
        await _reply_safely(
            update.message,
            "سؤال درباره‌ی استاد یا درس را بفرست تا همان را با تحلیل بدون سانسور بررسی کنم.\n"
            "این درخواست تا ۱۰ دقیقه منتظر می‌ماند.",
            reply_markup=quick_action_keyboard(getattr(update.message.chat, "type", None)),
        )
        return

    if waiting_since:
        user_data.pop(UNCENSORED_WAIT_KEY, None)
        await _deep_command_inner(update, context, "deep", question_override=user_text)
        return

    try:
        placeholder = await update.message.reply_text("در حال بررسی…")
    except (BadRequest, TelegramError) as exc:
        # پیام «در حال بررسی» فقط آرامش‌بخش است؛ اگر تلگرام ردش کرد، متن اصلی
        # را بدون آن می‌فرستیم و هندلر نباید بشکند.
        log.warning("ارسال پیام موقت ناموفق: %s", exc)
        placeholder = None
    try:
        await update.message.chat.send_action(ChatAction.TYPING)
    except TelegramError as exc:
        log.debug("ارسال اکشن typing ناموفق: %s", exc)

    _context_text, stats = STORE.build_context(user_text)
    log.info(
        "سوال: %s | کلیدواژه‌ها: %s | زمینه: %s کاراکتر (~%s توکن) | استادها: %s | درس‌ها: %s",
        user_text[:60],
        stats["keywords"],
        stats["chars"],
        stats["tokens"],
        stats["professors"],
        stats["courses"],
    )

    facts = fallback.answer(STORE, user_text)
    reaction_emoji = None
    if facts:
        reaction_emoji = reactions.reaction_for_query(STORE, user_text, facts)
        await _react_to_message(update.message, context.bot, reaction_emoji)

    # با MODEL_SUMMARY=1 هر پیام با مدل محلی + لایهٔ ادعاهای مستند (deep.analyze)
    # تحلیل می‌شود؛ پاسخ قطعی فقط وقتی می‌آید که مدل در دسترس نباشد یا تحلیل رد شود.
    answer = ""
    model_failed = False
    if MODEL_SUMMARY:
        try:
            result = await asyncio.to_thread(_analyze_serialized, STORE, user_text, "local")
            answer = compose_auto_text(STORE, user_text, result)
            if not answer and result.get("model_failed"):
                model_failed = True
        except llm.LLMError as exc:
            log.error("خطای مدل: %s", exc)
            model_failed = True
        except Exception:
            log.exception("خطای پیش‌بینی‌نشدهٔ مدل")
            model_failed = True

    useful = bool(answer)

    if facts:
        if useful:
            final = f"{facts}\n\n🤖 جمع‌بندی مدل:\n{answer}"
        else:
            final = facts + (fallback.OFFLINE_NOTE if model_failed else "")
        log.info(
            "پاسخ قطعی ارسال شد (جمع‌بندی مدل: %s | مدل صدا زده شد: %s).", useful, MODEL_SUMMARY
        )
    elif answer:
        final = answer
    elif not MODEL_SUMMARY:
        log.info("سوال خارج از دیتا و جمع‌بندی مدل خاموش است ⇒ راهنما ارسال شد.")
        final = GREETING
    else:
        log.error("نه مدل پاسخ داد و نه پاسخی از دیتا ساخته شد.")
        final = FALLBACK_MESSAGE
    answer = final
    if placeholder is not None:
        try:
            await placeholder.delete()
        except TelegramError:
            pass

    # دکمه‌ی «تحلیل با مدل» فقط زیر پاسخ واقعی داده می‌آید (نه پیام راهنما)
    keyboard = None
    if facts:
        user = getattr(update.message, "from_user", None)
        keyboard = deep_keyboard(user_text, getattr(user, "id", None))

    await _reply_safely(update.message, answer, reply_markup=keyboard)
    if facts and reaction_emoji in memes.FUNNY_REACTIONS:
        await _send_meme(update.message, user_text, reaction_emoji)


async def auto_stop(app, minutes: float) -> None:
    """بعد از مدت مشخص، polling را تمیز می‌بندد (برای چرخش بین runهای Actions).

    اگر تحلیلی در جریان باشد، تا پایانش (با سقف مهلت) صبر می‌کند؛ خاموشی
    وسط تحلیل یعنی پاسخ کاربر گم می‌شود ولی سهمیه‌اش کم شده است.
    """
    await asyncio.sleep(minutes * 60)
    deadline = time.monotonic() + SHUTDOWN_GRACE_SECONDS
    while ACTIVE_ANALYSES > 0 and time.monotonic() < deadline:
        log.info("خاموشی به تعویق افتاد: %s تحلیل در جریان است.", ACTIVE_ANALYSES)
        await asyncio.sleep(2)
    if ACTIVE_ANALYSES > 0:
        log.warning(
            "مهلت خاموشی تمام شد و %s تحلیل هنوز در جریان ماند؛ نمونه بسته می‌شود.",
            ACTIVE_ANALYSES,
        )
    log.info("زمان اجرای برنامه‌ریزی‌شده (%.0f دقیقه) تمام شد؛ خاموشی تمیز.", minutes)
    # Application.stop() به‌تنهایی run_polling() را از حلقه‌ی run_forever بیرون
    # نمی‌آورد؛ این کار باعث می‌شد runner تا سقف ۶ ساعت زنده بماند و به‌زور
    # timeout شود. stop_running حلقه را متوقف می‌کند تا run_polling بتواند
    # updater و application را طبق چرخه‌ی خاموشی خودش جمع کند.
    app.stop_running()


async def on_startup(app) -> None:
    global PENDING_BASELINE
    # خط مبنای صف تلگرام پیش از polling: آپدیت‌های با شناسه‌ی پایین‌تر از این،
    # در زمان خاموشی مانده‌اند. اگر خواندن خطا داد، baseline خالی می‌ماند و همه
    # پیام‌ها عادی پردازش می‌شوند (حالت امن‌تر: پاسخ بده تا سکوت).
    try:
        latest = await app.bot.get_updates(offset=-1, limit=1, timeout=0)
        if latest:
            PENDING_BASELINE = latest[-1].update_id + 1
            if len(latest) >= BASELINE_PENDING_THRESHOLD:
                log.info("در صف تلگرام %s پیام منتظر هست.", len(latest))
            log.info("خط مبنای صف پیام‌ها ثبت شد (update_id=%s).", PENDING_BASELINE)
    except Exception as exc:
        log.warning("ثبت خط مبنای صف پیام‌ها ناموفق بود؛ همه پیام‌ها عادی پردازش می‌شوند: %s", exc)
    if RUN_DURATION_MINUTES > 0:
        app.create_task(auto_stop(app, RUN_DURATION_MINUTES))
        log.info(
            "این نمونه %.0f دقیقه اجرا می‌شود، سپس جایش را به run بعدی می‌دهد.", RUN_DURATION_MINUTES
        )
    global MODEL_READY
    if not (MODEL_SUMMARY or DEEP_ENABLED):
        log.info(
            "هم MODEL_SUMMARY و هم DEEP_MODE خاموش‌اند ⇒ پاسخ‌ها فقط از داده "
            "ساخته می‌شوند؛ نیازی به Ollama نیست."
        )
        return

    def enable_api_fallback() -> bool:
        """اگر مدل محلی نبود و حالت محلیِ بدون سانسور خاموش است، API جایگزین شود."""
        if (
            DEEP_ENABLED
            and api_llm.enabled()
            and not MODEL_SUMMARY
            and not deep.UNCENSORED_LOCAL_ONLY
        ):
            global MODEL_READY
            MODEL_READY = True
            log.info(
                "حالت «تحلیل با مدل» از طریق API «%s» فعال شد (دکمه‌ی زیر پاسخ + /deep).",
                api_llm.model_label(),
            )
            return True
        return False

    if not llm.server_reachable():
        # رانر مهمان Ollama ندارد؛ انتظار طولانی فقط راه‌اندازی ربات را
        # عقب می‌اندازد و کاربر هم تا آن موقع بی‌پاسخ می‌ماند.
        log.info(
            "سرویس Ollama روی %s بالا نیست.",
            llm.OLLAMA_HOST,
        )
        if not enable_api_fallback():
            log.info("حالت مدل غیرفعال می‌ماند و پاسخ‌ها فوری از داده ساخته می‌شوند.")
        return
    if not llm.wait_for_server(timeout=120):
        log.error("سرویس Ollama در %s بالا نیامد.", llm.OLLAMA_HOST)
        if not enable_api_fallback():
            log.error("حالت مدل غیرفعال می‌ماند.")
        return
    log.info("سرویس Ollama در دسترس است (%s).", llm.OLLAMA_HOST)
    if not llm.model_is_available():
        log.error(
            "مدل «%s» نصب نیست (ollama pull %s).",
            llm.MODEL_NAME,
            llm.MODEL_NAME,
        )
        if not enable_api_fallback():
            log.error("حالت مدل غیرفعال می‌ماند.")
        return
    MODEL_READY = True
    log.info("حالت «تحلیل با مدل» محلی فعال شد (دکمه‌ی زیر پاسخ + /deep).")
    # بارگذاری مدل در حافظه پس‌زمینه انجام می‌شود تا شروع ربات منتظر آن نماند.
    log.info("مدل «%s» در پس‌زمینه در حال بارگذاری در حافظه است.", llm.MODEL_NAME)
    app.create_task(asyncio.to_thread(llm.preload))


POLL_RETRY_DELAYS = (5, 15, 30, 60, 120, 300)


def build_application():
    """یک Application تازه با همه‌ی هندلرها می‌سازد.

    هر تلاش polling باید نمونه‌ی تازه بگیرد: `run_polling()` در پایان کار
    event loop را می‌بندد و استفاده‌ی دوباره از همان نمونه بلافاصله با
    «RuntimeError: Event loop is closed» شکست می‌خورد. پیش‌تر همین اتفاق
    باعث می‌شد پس از یک قطعی شبکه، retryها تا آخر عمر job هیچ‌وقت وصل نشوند.
    """
    app = ApplicationBuilder().token(TELEGRAM_BOT_TOKEN).post_init(on_startup).build()
    app.add_handler(CommandHandler(["start", "help"], start_command))
    app.add_handler(CommandHandler("deep", deep_command))
    app.add_handler(CommandHandler("api", api_command))
    app.add_handler(CallbackQueryHandler(deep_callback, pattern=r"^deep:"))
    app.add_handler(CallbackQueryHandler(api_callback, pattern=r"^api:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))
    app.add_error_handler(on_error)
    return app


def _run_polling_with_retries(app_or_factory, attempts: int = 0) -> None:
    """polling با retry پس از خطای شبکه/تلگرام؛ بی‌نهایت تا قطع دستی.

    `attempts=0` یعنی تا وقتی کاربر خودش متوقفش نکند. ورودی می‌تواند یک
    Application آماده یا یک سازنده (factory) باشد؛ در حالت دوم هر تلاش نمونه‌ی
    تازه می‌گیرد تا retry واقعاً بتواند وصل شود.
    """
    if callable(app_or_factory) and not hasattr(app_or_factory, "run_polling"):

        def factory():
            return app_or_factory()

    else:

        def factory():
            return app_or_factory

    attempts_done = 0
    while attempts == 0 or attempts_done < attempts:
        attempts_done += 1
        app = factory()
        # run_polling در پایان، event loop را می‌بندد ولی asyncio policy همان
        # loop بسته را نگه می‌دارد؛ بدون نصب loop تازه، هر تلاش بعدی بلافاصله
        # «RuntimeError: Event loop is closed» می‌دهد و retry هیچ‌وقت وصل نمی‌شود.
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            # پیام‌های زمان خاموشی دور ریخته نمی‌شوند (پیش‌فرض DROP_PENDING خاموش).
            app.run_polling(drop_pending_updates=DROP_PENDING)
            log.info("ربات تمیز متوقف شد.")
            return
        except KeyboardInterrupt:
            log.info("ربات با کلید میانبر متوقف شد.")
            raise
        except Exception:
            if attempts_done >= len(POLL_RETRY_DELAYS):
                delay = POLL_RETRY_DELAYS[-1]
            else:
                delay = POLL_RETRY_DELAYS[min(attempts_done - 1, len(POLL_RETRY_DELAYS) - 1)]
            log.exception("polling با خطا قطع شد؛ %s ثانیه دیگر دوباره تلاش می‌کند.", delay)
            time.sleep(delay)
        finally:
            if not loop.is_closed():
                loop.close()


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        log.error("متغیر محیطی TELEGRAM_BOT_TOKEN تنظیم نشده است.")
        raise SystemExit(1)

    import resilience

    try:
        with resilience.InstanceLock():
            status = resilience.health_check(
                Path(__file__).resolve().parent,
                token_env="TELEGRAM_BOT_TOKEN",  # noqa: S106
                ollama_host=llm.OLLAMA_HOST,
                logger=resilience.StructuredLogger(),
            )
            if not status.ok:
                log.warning("بررسی سلامت با هشدار مواجه شد: %s", status.checks)

            # آمادگی مدل محلی تا اجرای on_startup معلوم نیست؛ آن وضعیت همان‌جا لاگ می‌شود.
            log.info(
                "🚀 ربات فعال شد | پاسخ سریع: همیشه | API «%s»: %s",
                api_llm.model_label(),
                "فعال" if can_offer_api() else "غیرفعال (کلید نیست)",
            )
            log.info(
                "🎟 سهمیه‌ی روزانه: مدل محلی %s بار · API %s بار برای هر کاربر | پشتیبان: %s",
                quota.LIMITS["deep"],
                quota.LIMITS["api"],
                "شاخه‌ی " + quota.STATE_BRANCH
                if QUOTA.remote and QUOTA.persist_remote
                else "فایل محلی",
            )
            # راه‌اندازی اجباری با تلاش دوباره: خطای لحظه‌ای شبکه نباید ربات را برای ساعت‌ها بخوابد.
            _run_polling_with_retries(build_application)
    except resilience.AlreadyRunning:
        log.warning("نمونهٔ دیگری از ربات قفل تک‌نمونه‌ای را در اختیار دارد؛ خروج تمیز.")


if __name__ == "__main__":
    main()
