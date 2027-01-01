"""
ربات دستیار انتخاب واحد با دانش‌نامه و مدل محلی.

در حالت Drive، شواهد از دانش‌نامهٔ همان منبع به مدل محلی (پیش‌فرض gemma3:4b)
داده می‌شوند. نام مبهم یا بی‌شاهد بدون حدس روشن می‌شود. اگر مدل پاسخ ناقص یا
تأییدنشده دهد، گزیدهٔ منتسب به همان استاد با برچسب گزارش دانشجویی ارائه می‌شود.
اگر مدل در دسترس نباشد، کاربر پیام صادقانه می‌گیرد، نه تحلیل ساختگی.

هیچ API key ای لازم نیست. مسیر ابری اختیاری و جداست (دکمه‌ی «⚡ تحلیل با API»).

اجرا:
    ollama serve
    ollama pull gemma3:4b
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
from knowledge import drive_rag
from prompts import (
    FALLBACK_MESSAGE,
    GREETING,
    MODEL_UNAVAILABLE_MESSAGE,
    NO_DATA_MESSAGE,
    REJECTED_MESSAGE,
)
from retrieval import DataStore
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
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
PENDING_BASELINE: int | None = None  # اختیاری؛ هرگز صف تلگرام را برای یافتنش خالی نمی‌کنیم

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

KNOWLEDGE_SOURCE = os.getenv("KNOWLEDGE_SOURCE", "drive").strip().lower()
DRIVE_DOCUMENT: drive_rag.DriveDocument | None = None
# در حالت Drive هیچ دادهٔ قدیمیِ مخزن وارد مسیر پاسخ و واکنش نمی‌شود.
STORE = None if KNOWLEDGE_SOURCE == "drive" else DataStore(".")
if STORE is not None:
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

    اگر خط مبنای اختیاری وجود نداشته باشد فقط عمر پیام بررسی می‌شود.
    این بررسی هیچ آپدیتی را از صف تلگرام حذف نمی‌کند. آستانه در اجرای Actions
    تا سقف نگهداری پیام تلگرام افزایش داده می‌شود تا سؤال‌ها پاسخ بگیرند.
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
    if KNOWLEDGE_SOURCE == "drive":
        greeting = (
            "سلام! 👋 من دستیار انتخاب واحد هستم. دربارهٔ درس‌ها، برنامه، "
            "پیش‌نیازها و تجربه‌های ثبت‌شده از استادها سؤال بپرس.\n\n"
            "پاسخ‌ها با مدل محلی و بر اساس دانش‌نامه تهیه می‌شوند و ممکن است "
            "ناقص یا قدیمی باشند؛ برای تصمیم نهایی اطلاعیهٔ رسمی آموزش را بررسی کن."
        )
    else:
        greeting = GREETING
    await _reply_safely(update.message, greeting)


def can_offer_api() -> bool:
    """در حالت دانش‌نامه فقط از مدل محلی استفاده کن."""
    return KNOWLEDGE_SOURCE != "drive" and api_llm.enabled()


def quota_line(user_id) -> str:
    """«⚡ ۱ از ۱» برای فوتر پاسخ ابری."""
    return (
        f"⚡ {fallback._fa(QUOTA.remaining(user_id, 'api'))} از {fallback._fa(QUOTA.limit('api'))}"
    )


def quota_exhausted_text(user_id) -> str:
    """پیام روشن وقتی سهمیه‌ی امروز تحلیل ابری تمام شده است."""
    limit = QUOTA.limit("api")
    return "\n".join(
        [
            f"⏳ سهمیه‌ی امروزت برای «{quota.KIND_LABEL['api']}» تمام شده است "
            f"({fallback._fa(limit)} از {fallback._fa(limit)}).",
            f"این سهمیه {quota.reset_text()} باز می‌شود.",
            "تحلیل محلی سهمیه ندارد؛ همین پرسش را بدون دکمه بفرست تا با مدل محلی جواب بگیری.",
        ]
    )


def api_keyboard(query: str, user_id: int | None = None) -> InlineKeyboardMarkup | None:
    """دکمه‌ی تحلیل ابری (۱ بار در روز برای هر کاربر)."""
    if not query.strip() or not can_offer_api():
        return None
    token = remember_query(query, user_id)
    left = QUOTA.remaining(user_id, "api")
    label = f"{API_BUTTON} · {fallback._fa(left)} از {fallback._fa(QUOTA.limit('api'))} امروز"
    return InlineKeyboardMarkup([[InlineKeyboardButton(label, callback_data=f"api:{token}")]])


def compose_answer(result: dict) -> str:
    """پیام کاربر از نتیجه‌ی تحلیل مدل محلی.

    اگر مدل در دسترس نباشد، کاربر دلیل را می‌شنود، نه تحلیل ساختگی. پاسخ‌های
    ساخت‌یافته، روشن‌سازی و خودداری بدون برچسب «تحلیل مدل» ارسال می‌شوند؛
    در Drive پاسخ ساخت‌یافته می‌تواند گزیدهٔ منتسب به دانش‌نامه باشد که پس از
    پاسخ ناقص یا نامعتبر مدل جای آن را گرفته است.
    """
    text = (result.get("text") or "").strip()
    if result.get("ok") and text:
        if result.get("clarification") or result.get("abstained") or result.get("structured"):
            return text
        model = result.get("model") or llm.MODEL_NAME
        return f"🤖 تحلیل مدل محلی ({model})\n\n{text}"

    if result.get("no_data"):
        if KNOWLEDGE_SOURCE == "drive":
            return "🔍 برای این پرسش شاهدی در دانش‌نامه پیدا نکردم؛ نام دقیق درس یا استاد را بنویس."
        return NO_DATA_MESSAGE
    if result.get("model_failed"):
        return MODEL_UNAVAILABLE_MESSAGE
    return REJECTED_MESSAGE


def compose_api_text(result: dict, user_id=None) -> str:
    """متن پیام تحلیل ابری: تحلیل API یا شفاف‌سازی شکست (بدون پاسخ داده‌محور)."""
    text = (result.get("text") or "").strip()
    if result.get("ok") and text:
        # روشن‌سازی/خودداری/حقیقت رسمی بدون درخواست API ساخته می‌شوند؛
        # نه برچسب API می‌گیرند و نه سهمیه مصرف می‌کنند.
        if not result.get("model_called", True):
            if user_id is not None:
                QUOTA.refund(user_id, "api")
                log.info(
                    "سهمیه‌ی API برگشت خورد؛ پاسخی بدون فراخوانی مدل ساخته شد (کاربر %s).", user_id
                )
            return text
        lines = [f"{API_BUTTON} ({result.get('model') or api_llm.model_label()})", "", text]
        if user_id is not None:
            lines.extend(["", f"🎟 سهمیه‌ی امروز: {quota_line(user_id)}"])
        return "\n".join(lines)

    # شکست: صادقانه بگو چرا. فقط «مدل/سرویس در دسترس نبود» خطای زیرساخت است و
    # سهمیه برمی‌گردد؛ تحلیلی که مدل ساخته ولی اعتبارسنجی ردش کرده سهمیه را
    # مصرف می‌کند. پیام باید همین را بگوید، نه اینکه همیشه ادعای برگشت کند.
    reason = (result.get("reason") or "دلیل نامشخص").strip().rstrip(".").strip()
    if result.get("no_data"):
        head = "⚠️ برای این پرسش داده‌ای در آرشیو نیست و درخواست به API فرستاده نشد."
        refunded = True
    elif result.get("model_failed"):
        head = f"⚠️ سرویس API در دسترس نبود ({reason})."
        refunded = True
    else:
        head = f"⚠️ تحلیل API با داده هم‌خوان نبود و نمایش داده نشد ({reason})."
        refunded = False
    if user_id is None:
        return head
    if refunded:
        QUOTA.refund(user_id, "api")
        log.info("سهمیه‌ی API برای کاربر %s برگشت داده شد.", user_id)
    note = "این درخواست از سهمیه کم نشد" if refunded else "این درخواست از سهمیه کم شد"
    return f"{head}\n🎟 سهمیه‌ی امروز: {quota_line(user_id)} ({note})"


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
            if KNOWLEDGE_SOURCE == "drive":
                if provider != "local":
                    return {"ok": False, "model_failed": True, "reason": "API ابری غیرفعال است"}
                return drive_rag.analyze(DRIVE_DOCUMENT, query)
            return deep.analyze(store, query, provider=provider)
    finally:
        with ACTIVE_ANALYSES_LOCK:
            ACTIVE_ANALYSES -= 1


async def _analyze_local(store, question: str) -> dict:
    """تحلیل با مدل محلی، در thread جدا (چون تا یک دقیقه طول می‌کشد)."""
    try:
        return await asyncio.to_thread(_analyze_serialized, store, question, "local")
    except Exception:
        log.exception("تحلیل مدل محلی با خطای پیش‌بینی‌نشده متوقف شد.")
        return {"ok": False, "text": "", "model_failed": True, "reason": "خطای پیش‌بینی‌نشده"}


async def _try_reply(message, text: str):
    """پیام موقت (مثل «در حال بررسی…»)؛ خطای تلگرام فقط لاگ می‌شود."""
    try:
        return await message.reply_text(text)
    except (BadRequest, TelegramError) as exc:
        log.warning("ارسال پیام موقت ناموفق: %s", exc)
        return None


async def _replace_or_send(message, placeholder, text: str, reply_markup=None) -> None:
    """پیام موقت را پاک می‌کند و پاسخ نهایی را می‌فرستد."""
    if placeholder is not None:
        try:
            await placeholder.delete()
        except TelegramError:
            pass
    await _reply_safely(message, text, reply_markup=reply_markup)


PROGRESS_TEXT = {
    "local": (
        "🧠 در حال تحلیل با مدل محلی «{model}»…\n"
        "روی پردازنده ممکن است چند دقیقه طول بکشد؛ لازم نیست کاری کنی."
    ),
    "api": ("⚡ در حال تحلیل با API «{model}»…\nمعمولاً کمتر از ۳۰ ثانیه طول می‌کشد."),
}


async def answer_locally(message, question: str) -> str:
    """پاسخ مدل محلی برای یک پرسش (`/deep` هم از همین مسیر می‌آید).

    پیش از تحلیل یک پیام «در حال تحلیل» می‌فرستد تا کاربر منتظر نماند؛ در
    پایان همان پیام پاک و پاسخ مدل ارسال می‌شود.
    """
    placeholder = await _try_reply(message, PROGRESS_TEXT["local"].format(model=llm.MODEL_NAME))
    result = await _analyze_local(STORE, question)
    meta = result.get("meta") or {}
    claims = meta.get("claim_rag") or {}
    log.info(
        "پاسخ مدل محلی: ok=%s | دلیل=%s | %s ثانیه | زمینه %s کاراکتر | ادعا %s تعارض %s منابع %s",
        result.get("ok"),
        result.get("reason"),
        result.get("elapsed", 0),
        meta.get("chars"),
        claims.get("claims", 0),
        claims.get("conflicts", 0),
        claims.get("sources", []),
    )
    answer = compose_answer(result)
    await _replace_or_send(message, placeholder, answer)
    return answer


async def run_api_analysis(store, query: str, user_id=None) -> str:
    """تحلیل ابری سهمیه‌دار؛ خطای زیرساخت سهمیه را برمی‌گرداند."""
    if user_id is not None and not QUOTA.consume(user_id, "api"):
        return quota_exhausted_text(user_id)
    try:
        result = await asyncio.to_thread(_analyze_serialized, store, query, "api")
    except Exception:
        if user_id is not None:
            QUOTA.refund(user_id, "api")
        log.exception("تحلیل API برای کاربر %s با خطای زیرساخت متوقف شد.", user_id)
        return "⚠️ سرویس تحلیل موقتاً در دسترس نیست؛ سهمیه‌ی این درخواست برگردانده شد. کمی بعد دوباره تلاش کن."

    log.info(
        "تحلیل API: %s | ok=%s | دلیل=%s | %s ثانیه | زمینه %s کاراکتر | کاربر %s",
        query[:50],
        result.get("ok"),
        result.get("reason"),
        result.get("elapsed", 0),
        (result.get("meta") or {}).get("chars"),
        user_id,
    )
    return compose_api_text(result, user_id=user_id)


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


async def api_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """دکمه‌ی «⚡ تحلیل با API» زیر پاسخ."""
    callback = update.callback_query
    if callback is None:
        return
    await callback.answer()
    # دکمه‌های قدیمی یا ساختگی نباید در حالت Drive به مسیر تحلیل ابری برسند.
    if not can_offer_api():
        await _edit_or_split(
            callback,
            "⚠️ تحلیل ابری غیرفعال است؛ پرسش را بدون دستور بفرست تا مدل محلی پاسخ دهد.",
        )
        return

    user_id = getattr(getattr(callback, "from_user", None), "id", None)
    token = (callback.data or "").split(":", 1)[-1]
    entry = recall_query(token, user_id)
    if entry is None:
        await _edit_or_split(
            callback,
            "⌛️ این دکمه منقضی شده یا برای کاربر دیگری است؛ لطفاً پرسش را دوباره بفرست.",
        )
        return

    if user_id is not None and QUOTA.remaining(user_id, "api") <= 0:
        await _edit_or_split(callback, quota_exhausted_text(user_id))
        return

    await _edit_or_split(callback, PROGRESS_TEXT["api"].format(model=api_llm.model_label()))
    text = await run_api_analysis(STORE, entry["query"], user_id=user_id)
    await _edit_or_split(callback, text)


async def _analysis_command(update: Update, context: ContextTypes.DEFAULT_TYPE, kind: str) -> None:
    if not update.message:
        return
    if not is_addressed_to_bot(update, context):
        return
    if await _maybe_replacement(update, context):
        return
    try:
        await _analysis_command_inner(update, context, kind)
    except Exception:
        log.exception("خطای پیش‌بینی‌نشده در دستور تحلیل؛ پیام جایگزین فرستاده شد.")
        try:
            await _reply_safely(update.message, FALLBACK_MESSAGE)
        except Exception:
            log.exception("ارسال پیام جایگزین هم ناموفق بود.")


async def _analysis_command_inner(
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

    # `/deep` همان مسیر پاسخ محلی است (بی‌سهمیه و با همان اعتبارسنجی)؛ فقط
    # برای کسانی که عادت به دستور دارند نگه داشته شده.
    if kind == "deep":
        if KNOWLEDGE_SOURCE == "drive":
            question = _drive_question_for_update(question, update, context)
        await answer_locally(update.message, question)
        return

    if not can_offer_api():
        if KNOWLEDGE_SOURCE == "drive":
            message = "⚠️ این نسخه از مدل محلی استفاده می‌کند؛ تحلیل ابری غیرفعال است.\n"
        else:
            message = "⚠️ حالت API تنظیم نشده است (کلید API در Secrets نیست).\n"
        await _reply_safely(
            update.message,
            message + "همین پرسش را بدون دستور بفرست تا با مدل محلی جواب بگیری.",
        )
        return

    user_id = getattr(getattr(update.message, "from_user", None), "id", None)
    if user_id is not None and QUOTA.remaining(user_id, "api") <= 0:
        await _reply_safely(update.message, quota_exhausted_text(user_id))
        return

    placeholder = await _try_reply(
        update.message, PROGRESS_TEXT["api"].format(model=api_llm.model_label())
    )
    text = await run_api_analysis(STORE, question, user_id=user_id)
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
    """/deep <سوال> — تحلیل با مدل محلی (همان مسیر پاسخ عادی)."""
    await _analysis_command(update, context, "deep")


async def api_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/api <سوال> — تحلیل با سرویس ابری."""
    await _analysis_command(update, context, "api")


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


def _chat_memory(context) -> dict:
    """حافظه‌ی سبک گفتگو (per-chat، در RAM): فقط آخرین استادِ نام‌برده."""
    memory = getattr(context, "chat_data", None)
    if memory is None:
        memory = getattr(context, "user_data", None)
    if memory is None:
        memory = {}
    return memory


def _resolve_question(user_text: str, context) -> str:
    """پرسش پیگیری («غیابش چطوره؟») را به استادِ همین گفتگو وصل می‌کند.

    فقط وقتی پرسش نام صریح ندارد، اشاره‌ی ضمیر دارد و آخرین استادِ نام‌برده
    تازه است (۱۰ دقیقه). در غیر این صورت متن دست‌نخورده می‌ماند و مسیر
    روشن‌سازیِ deep از حدس‌زدن درباره‌ی شخص اشتباه جلوگیری می‌کند.
    """
    try:
        memory = _chat_memory(context)
        last = memory.get("last_professor") or {}
        names = deep._names_in_query(STORE, user_text)
        if names:
            memory["last_professor"] = {"name": names[0], "ts": time.time()}
            return user_text
        reference = deep.followup_reference(STORE, user_text, last.get("name"), last.get("ts"))
        if reference:
            log.info("پرسش پیگیری به استاد «%s» از حافظه‌ی گفتگو وصل شد.", reference)
            return f"درباره‌ی استاد {reference}: {user_text}"
    except Exception as exc:
        # حافظه‌ی گفتگو فقط تقویت است؛ خطایش نباید مسیر اصلی پاسخ را عوض کند.
        log.warning("وصل‌کردن پرسش پیگیری ناموفق بود؛ متن اصلی تحلیل می‌شود: %s", exc)
    return user_text


DRIVE_FOLLOWUP_TTL_SECONDS = 600


def _resolve_drive_question(user_text: str, context, *, chat_id, user_id) -> str:
    """Resolve only explicit pronouns, using this document and this user/chat's RAM.

    A comparison, unknown name, expired reference, or a different course must
    never be silently attached to a previous professor. No legacy index is read.
    """
    memory = getattr(context, "user_data", None)
    document = DRIVE_DOCUMENT
    if document is None or memory is None or chat_id is None or user_id is None:
        return user_text
    match = document.identify_professors(user_text)
    key = "drive_last_professor"
    if match.ambiguous or match.unknown or len(match.names) > 1:
        memory.pop(key, None)
        return user_text
    if len(match.names) == 1:
        memory[key] = {"name": match.names[0], "chat": chat_id, "user": user_id, "ts": time.time()}
        return user_text
    courses, _ = document._course_mentions(user_text)
    if courses:
        memory.pop(key, None)
        return user_text
    last = memory.get(key) or {}
    age = time.time() - last.get("ts", 0)
    if age < 0 or age > DRIVE_FOLLOWUP_TTL_SECONDS:
        memory.pop(key, None)
        return user_text
    if (
        last.get("chat") == chat_id
        and last.get("user") == user_id
        and last.get("name") in document.professors
        and drive_rag.has_followup_reference(user_text)
    ):
        return f"دربارهٔ استاد {last['name']}: {user_text}"
    return user_text


def _drive_question_for_update(user_text: str, update: Update, context) -> str:
    message = update.message
    chat_id = getattr(message, "chat_id", None)
    if chat_id is None:
        chat_id = getattr(getattr(message, "chat", None), "id", None)
    user_id = getattr(getattr(message, "from_user", None), "id", None)
    return _resolve_drive_question(user_text, context, chat_id=chat_id, user_id=user_id)


async def _handle_message_inner(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    user_text = update.message.text.strip()
    # حذف منشن ربات از متن سوال، تا در جست‌وجوی کلیدواژه‌ای نویز نسازد
    if context.bot.username:
        user_text = user_text.replace(f"@{context.bot.username}", " ").strip()
    if not user_text:
        return

    # حافظهٔ Drive جداست و تنها نام‌هایی را می‌شناسد که در خود دانش‌نامه‌اند.
    if KNOWLEDGE_SOURCE == "drive":
        question = _drive_question_for_update(user_text, update, context)
    else:
        question = _resolve_question(user_text, context)

    placeholder = await _try_reply(update.message, "در حال بررسی…")
    try:
        await update.message.chat.send_action(ChatAction.TYPING)
    except TelegramError as exc:
        log.debug("ارسال اکشن typing ناموفق: %s", exc)

    # واکنش و میمِ نسخهٔ قدیمی بر داده‌های دیگر متکی‌اند؛ در حالت Drive خاموش‌اند.
    facts = None
    reaction_emoji = None
    if KNOWLEDGE_SOURCE != "drive":
        facts = fallback.answer(STORE, user_text)
        if facts:
            reaction_emoji = reactions.reaction_for_query(STORE, user_text, facts)
            await _react_to_message(update.message, context.bot, reaction_emoji)

    result = await _analyze_local(STORE, question)
    meta = result.get("meta") or {}
    claims = meta.get("claim_rag") or {}
    # متن سؤال دانشجو (و محتوای فایل خصوصی) در لاگ Actions ذخیره نمی‌شود.
    log.info(
        "پاسخ | منبع=%s | ok=%s | دلیل=%s | %s ثانیه | زمینه %s کاراکتر | ادعا %s تعارض %s منابع %s",
        KNOWLEDGE_SOURCE,
        result.get("ok"),
        result.get("reason"),
        result.get("elapsed", 0),
        meta.get("chars"),
        claims.get("claims", 0),
        claims.get("conflicts", 0),
        claims.get("sources", []),
    )
    answer = compose_answer(result)

    # دکمه‌ی ابری فقط زیر پاسخ واقعی می‌آید، نه زیر پیام‌های وضعیت.
    user = getattr(update.message, "from_user", None)
    keyboard = api_keyboard(question, getattr(user, "id", None)) if result.get("ok") else None
    await _replace_or_send(update.message, placeholder, answer, reply_markup=keyboard)
    if facts and reaction_emoji in memes.FUNNY_REACTIONS:
        await _send_meme(update.message, user_text, reaction_emoji)


async def auto_stop(app, minutes: float) -> None:
    """بعد از مدت مشخص، polling را تمیز می‌بندد (برای چرخش بین runهای Actions).

    پیش از دستور توقف، به تحلیل جاری تا سقف مهلت فرصت می‌دهد. خود کتابخانه
    ممکن است برای صف داخلی بیشتر صبر کند؛ supervisor عمر فرایند را محدود می‌کند.
    """
    await asyncio.sleep(minutes * 60)
    # در فرصت خاموشی دیگر پیام تازه‌ای از تلگرام نگیریم؛ پیام‌های جدید برای
    # نمونهٔ بعدی در صف می‌مانند و تحلیل‌های موجود فرصت پایان دارند.
    updater = getattr(app, "updater", None)
    if updater is not None and getattr(updater, "running", False):
        try:
            await updater.stop()
        except Exception:
            log.exception("متوقف‌کردن polling پیش از خاموشی ناموفق بود.")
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
    # getUpdates(offset=-1) همهٔ آپدیت‌های قدیمی‌تر را از صف تلگرام حذف می‌کند.
    # در زمان تعویض runner هیچ getUpdates آزمایشی نفرست؛ polling معمولی پیام‌ها
    # را با drop_pending_updates=False دریافت می‌کند.
    PENDING_BASELINE = None
    if RUN_DURATION_MINUTES > 0:
        app.create_task(auto_stop(app, RUN_DURATION_MINUTES))
        log.info(
            "این نمونه %.0f دقیقه اجرا می‌شود، سپس جایش را به run بعدی می‌دهد.", RUN_DURATION_MINUTES
        )
    # مدل محلی تنها منبع پاسخ است؛ پس آماده‌بودنش را همین‌جا بررسی و مدل را
    # گرم می‌کنیم تا اولین پرسش کاربر معطل بارگذاری وزن‌ها نماند.
    if not llm.server_reachable():
        log.error(
            "سرویس Ollama روی %s بالا نیست؛ تا آماده شدنش کاربران پیام «مدل در دسترس نیست» می‌گیرند.",
            llm.OLLAMA_HOST,
        )
        return
    if not llm.wait_for_server(timeout=120):
        log.error("سرویس Ollama در %s بالا نیامد.", llm.OLLAMA_HOST)
        return
    log.info("سرویس Ollama در دسترس است (%s).", llm.OLLAMA_HOST)
    if not llm.model_is_available():
        log.error(
            "مدل «%s» نصب نیست (ollama pull %s)؛ تا نصب شدنش کاربران پیام «مدل در دسترس نیست» می‌گیرند.",
            llm.MODEL_NAME,
            llm.MODEL_NAME,
        )
        return
    log.info("مدل «%s» آماده است؛ در پس‌زمینه در حافظه گرم می‌شود.", llm.MODEL_NAME)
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


def initialize_knowledge() -> None:
    """بارگذاری اجباری دانش‌نامه؛ در خطا به دادهٔ قدیمی سوییچ نمی‌کند."""
    global DRIVE_DOCUMENT
    if KNOWLEDGE_SOURCE not in {"legacy", "drive"}:
        raise ValueError("KNOWLEDGE_SOURCE باید legacy یا drive باشد")
    if KNOWLEDGE_SOURCE == "drive":
        path = os.getenv("DRIVE_KNOWLEDGE_PATH", drive_rag.DEFAULT_PATH)
        DRIVE_DOCUMENT = drive_rag.DriveDocument.from_path(path)
        log.info("دانش‌نامهٔ Drive آماده شد (%s بخش قابل جست‌وجو).", len(DRIVE_DOCUMENT.chunks))


def main() -> None:
    if not TELEGRAM_BOT_TOKEN:
        log.error("متغیر محیطی TELEGRAM_BOT_TOKEN تنظیم نشده است.")
        raise SystemExit(1)

    import resilience

    try:
        with resilience.InstanceLock():
            try:
                initialize_knowledge()
            except (OSError, UnicodeError, ValueError):
                log.error("بارگذاری دانش‌نامه ناموفق بود؛ ربات بدون منبع درست شروع نمی‌شود.")
                raise SystemExit(1) from None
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
