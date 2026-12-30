"""استخراج ادعای مستند از مکالمات ناشناس‌سازی‌شده + تشخیص تعارض و قدمت.

هر ادعا دارای: متن، استاد، درس، جنبه، قطبیت، منبع (message_id/date/thread)،
میزان اطمینان و وضعیت (verified / conflicting / outdated / unverified) است.
هیچ ادعای تأییدنشده‌ای به‌عنوان حقیقت قطعی ذخیره نمی‌شود.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

import requests

from knowledge.anonymize import anonymize_text, has_pii
from knowledge.conversation import ConversationMessage, context_block


def _dummy_message() -> ConversationMessage:
    """پیام ساختگی برای ارزیابی مستقل یک بستر (بدون منبع پیام واقعی)."""
    return ConversationMessage(
        message_id=0, date="2026-01-01", year="2026", sender="benchmark",
        text="", reply_to=None, thread_id=0, depth=0,
        source={"export": "benchmark", "message_id": 0, "date": "2026-01-01"},
    )

ASPECTS = {"grading", "attendance", "teaching", "exam", "behavior", "resources", "schedule", "availability", "other"}
POLARITIES = {"positive", "negative", "neutral", "mixed", "question"}
EVIDENCE_WEIGHT = {"direct": 1.0, "form": 1.0, "hearsay": 0.85, "other": 0.8, "question": 0.3}
TIME_WEIGHT = {"2026": 1.0, "2025": 0.95}
TIME_SENSITIVE = {"schedule", "availability", "exam"}
OUTDATED_BEFORE = "2025-07-01"          # حدود ۱۸ ماه پیش از ۲۰۲۶-۱۲-۳۰
CONFIDENCE_THRESHOLD = 0.6

OPINION_MARKERS = (
    "نمره", "حضور", "غیاب", "امتحان", "میانترم", "میان‌ترم", "جزوه", "تدریس",
    "اکی", "اوکی", "عالی", "خوب", "بد ", "افتضاح", "پاس", "سخت", "راحت",
    "پیشنهاد", "منصف", "سختگیر", "تجربه", "داشتم", "برداشتم", "نمره‌دهی",
    "تصحیح", "سوال", "تست", "تشریحی", "ارفاق", "دست باز", "داغون", "قوی",
    "ضعیف", "مسلط", "توضیح", "کلاس", "خوبه", "بده", "رفتار", "اخلاق", "برخورد",
)
QUESTION_MARKERS = ("؟", "?", "چجور", "چطور", "چیه", "میدونه", "می‌دونه", "کسی", "آیا")
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
NUM_RE = re.compile(r"\b\d{1,2}:\d{2}\b|\b\d{1,4}\b")
LINK_RE = re.compile(r"(?:https?://|t\.me/)\S+")

SYSTEM = """تو استخراج‌کنندهٔ ادعای فارسی برای یک ربات دانشگاهی هستی.
به تو «بستر مکالمه» (ناشناس‌سازی‌شده) و «پیام فعلی» داده می‌شود.
وظیفه: فقط ادعاها/تجربه‌های واقعی دربارهٔ استاد، درس، تدریس، سخت‌گیری، امتحان،
نمره‌دهی، حضور و غیاب، رفتار و منابع را استخراج کن.
قواعد:
- پیام فعلی را با والدها و پیام‌های نزدیک همان بحث بفهم؛ ضمایر («ایشون»، «این درس»)
  را به همان استاد/درسی که در بستر آمده نسبت بده.
- پرسش خالی، فهرست لینک، شوخی بدون اطلاعات و بحث دربارهٔ خود ربات را حذف کن.
- هر ادعا باید عیناً مستند به متن باشد؛ عدد، ساعت، ترم، نام درس و امتیاز نساز.
- اگر منبع فقط شنیده/دیگران گفته‌اند، evidence را «hearsay» بگذار و confidence کمتر بده.
- خروجی **فقط** JSON معتبر: {"claims": [...]} یا {"claims": []}
- هر آیتم:
  {"professor": "نام یا null", "course": "نام درس یا null",
   "aspect": "grading|attendance|teaching|exam|behavior|resources|schedule|availability|other",
   "claim": "جملهٔ کوتاه فارسی مستند", "polarity": "positive|negative|neutral|mixed",
   "evidence": "direct|hearsay|form|other", "confidence": 0.0 تا 1.0,
   "terms": ["1404"]}
"""


def _fa_ascii(text: str) -> str:
    return str(text).translate(DIGITS)


def normalize_claim(text: str) -> str:
    t = _fa_ascii(text).replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", t)).strip().lower()


def is_candidate(msg: ConversationMessage, known_names: set[str], name_keys: list[tuple[str, str]]) -> bool:
    if len(msg.text) < 20:
        return False
    if "🧑‍🏫" in msg.text or "ارزیابی دانشجو از 1 تا 10" in msg.text:
        return True
    if len(LINK_RE.findall(msg.text)) >= 2:
        return False
    tokens = _fa_ascii(msg.text).replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ").lower().split()
    has_opinion = any(k in msg.text for k in OPINION_MARKERS)
    if not has_opinion and len(msg.text) < 45:
        return False
    if len(msg.text) < 90 and not has_opinion:
        return False
    if all(q in msg.text for q in QUESTION_MARKERS) and not any(k in msg.text for k in ("خوب", "بد", "سخت", "راحت", "افتضاح", "داشتم")):
        return False
    # نام استاد در پیام یا در بستر مکالمه آمده باشد
    hay = " ".join(tokens + [a["text"] for a in msg.ancestors])
    return any(key in hay for key, _ in name_keys)


def _extract_json(text: str) -> dict | None:
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(text[start : end + 1])
        return obj if isinstance(obj, dict) else None
    except ValueError:
        return None


class TeacherClient:
    """مدل محلی Ollama (هیچ دیتای خامی به API خارجی ارسال نمی‌شود)."""

    def __init__(
        self,
        model: str = "qwen3.5:4b",
        host: str = "http://127.0.0.1:11434",
        timeout: int = 240,
        num_ctx: int = 4096,
        max_tokens: int = 700,
    ):
        self.model = model
        self.host = host.rstrip("/")
        self.timeout = timeout
        self.num_ctx = num_ctx
        self.max_tokens = max_tokens
        self.calls = 0
        self.tokens = 0
        self.latency_s = 0.0
        self._lock = threading.Lock()

    def extract(self, context_text: str) -> list[dict]:
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": SYSTEM},
                {"role": "user", "content": context_text + "\n\nفقط JSON برگردان."},
            ],
            "stream": False,
            "think": False,
            "options": {
                "num_ctx": self.num_ctx,
                "num_predict": self.max_tokens,
                "temperature": 0.1,
                "top_p": 0.9,
            },
        }
        started = time.time()
        last_error = ""
        for attempt in range(3):
            try:
                resp = requests.post(f"{self.host}/api/chat", json=payload, timeout=self.timeout)
                if resp.status_code == 503 or resp.status_code == 429:
                    time.sleep(1.5 * (attempt + 1))
                    continue
                resp.raise_for_status()
                data = resp.json()
                with self._lock:
                    self.calls += 1
                    self.tokens += int(data.get("eval_count", 0) or 0) + int(data.get("prompt_eval_count", 0) or 0)
                    self.latency_s += time.time() - started
                obj = _extract_json((data.get("message") or {}).get("content", ""))
                return obj.get("claims", []) if isinstance(obj, dict) and isinstance(obj.get("claims"), list) else []
            except (requests.RequestException, ValueError) as exc:
                last_error = str(exc)
                time.sleep(1.0 * (attempt + 1))
        with self._lock:
            self.latency_s += time.time() - started
        raise RuntimeError(f"teacher extraction failed: {last_error}")


def _norm_entity(value: str) -> str:
    return re.sub(
        r"\s+", " ",
        _fa_ascii(value).replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ")
        .strip().lower(),
    )


def _canon_entity(value: str | None, allowed: set[str]) -> str | None:
    if not value:
        return None
    norm = _norm_entity(re.sub(r"^(استاد|آقای|خانم|دکتر)\s+", "", value.strip()))
    if norm in ("ناشناس", "نامشخص", "نمایندگان", "استاد", "دانشجو", "null", "none"):
        return None
    tokens = norm.split()
    for candidate in allowed:
        cn = _norm_entity(candidate)
        if norm == cn or norm in cn or cn in norm:
            return candidate
    # «استاد کارگر» ← «رضا کارگر» وقتی نام‌خانوادگی یکتاست
    if tokens:
        surname = tokens[-1]
        matches = [c for c in allowed if _norm_entity(c).split()[-1] == surname]
        if len(matches) == 1 and len(surname) >= 3:
            return matches[0]
    return None


def validate_claim(
    raw: dict,
    msg: ConversationMessage,
    context_text: str,
    known_names: set[str] | None = None,
    known_courses: set[str] | None = None,
) -> dict | None:
    if not isinstance(raw, dict):
        return None
    if msg is None:
        msg = _dummy_message()
    claim_text = anonymize_text(str(raw.get("claim", "")).strip())
    if len(claim_text) < 12 or has_pii(claim_text):
        return None
    # پرسش، ادعا نیست؛ مدل گاهی پرسش بستر را به‌جای تجربه برمی‌گرداند
    if claim_text.rstrip().endswith(("؟", "?")) or claim_text.startswith(("چطور ", "چیه ", "کی ", "آیا ")):
        return None
    aspect = str(raw.get("aspect", "other")).lower()
    polarity = str(raw.get("polarity", "neutral")).lower()
    evidence = str(raw.get("evidence", "other")).lower()
    if aspect not in ASPECTS or polarity not in POLARITIES or evidence not in EVIDENCE_WEIGHT:
        return None
    try:
        confidence = float(raw.get("confidence", 0.5))
    except (ValueError, TypeError):
        return None
    confidence = max(0.0, min(1.0, confidence))

    # پاسخ‌گری عددی: هر عدد در ادعا باید در بستر (ناشناس‌شده) باشد
    ctx_ascii = _fa_ascii(context_text)
    for num in set(NUM_RE.findall(_fa_ascii(claim_text))):
        if num not in ctx_ascii:
            return None

    professor = _canon_entity(str(raw.get("professor") or "").strip() or None, known_names) if known_names else str(raw.get("professor") or "").strip() or None
    course = _canon_entity(str(raw.get("course") or "").strip() or None, known_courses) if known_courses else str(raw.get("course") or "").strip() or None
    if known_names and not professor:
        return None  # استاد ناشناس/ساختگی ⇒ ادعا را کنار بگذار
    terms = [str(t) for t in (raw.get("terms") or []) if str(t).isdigit() and 1400 <= int(t) <= 1410][:4]
    if not terms:
        terms = sorted(set(re.findall(r"14\d{2}", _fa_ascii(context_text))))[:4]

    weight = EVIDENCE_WEIGHT[evidence]
    recency = TIME_WEIGHT.get(msg.year, 0.9)
    context_bonus = 1.02 if msg.ancestors else 1.0
    final_conf = round(min(1.0, confidence * weight * recency * context_bonus), 3)

    status = "verified"
    if final_conf < CONFIDENCE_THRESHOLD or evidence == "question":
        status = "unverified"
    elif aspect in TIME_SENSITIVE and msg.date < OUTDATED_BEFORE:
        status = "outdated"

    claim_id = hashlib.sha1(
        f"{msg.message_id}|{professor}|{aspect}|{normalize_claim(claim_text)}".encode("utf-8")
    ).hexdigest()[:16]
    return {
        "claim_id": claim_id,
        "professor": professor,
        "course": course,
        "aspect": aspect,
        "claim": claim_text,
        "polarity": polarity,
        "evidence": evidence,
        "confidence": final_conf,
        "status": status,
        "terms": terms,
        "source": msg.source,
        "context_used": bool(msg.ancestors or msg.thread_recent),
    }


def _load_checkpoint(path: Path | None) -> tuple[set[int], list[dict]]:
    """بارگذاری پیشرفت قبلی برای ادامهٔ امن پس از توقف ناگهانی."""
    done: set[int] = set()
    claims: list[dict] = []
    if path is None or not path.is_file():
        return done, claims
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            done.add(int(rec["message_id"]))
            claims.extend(rec.get("claims", []))
    return done, claims


def extract_all(
    messages: list[ConversationMessage],
    teacher: TeacherClient,
    name_keys: list[tuple[str, str]],
    known_names: set[str],
    known_courses: set[str],
    limit: int | None = None,
    workers: int = 1,
    checkpoint: Path | None = None,
    fresh: bool = False,
) -> list[dict]:
    candidates = [m for m in messages if is_candidate(m, known_names, name_keys)]
    # اولویت با تازه‌ترین و معتبرترین شواهد است تا توقف زودهنگام هم دانش کارآمدی بدهد؛
    # اجرای کامل با checkpoint(None) تمام ۴۵۸۳ نامزد را پوشش می‌دهد.
    candidates.sort(
        key=lambda m: (
            1 if "🧑‍🏫" in m.text else 0,
            m.date,
            1 if m.ancestors else 0,
        ),
        reverse=True,
    )
    if limit:
        candidates = candidates[:limit]

    def one(msg: ConversationMessage) -> list[dict]:
        block = context_block(msg)
        try:
            raw_claims = teacher.extract(block)
        except RuntimeError:
            return []
        return [c for c in (validate_claim(r, msg, block, known_names, known_courses) for r in raw_claims) if c]

    done_ids, claims = (set(), []) if fresh else _load_checkpoint(checkpoint)
    todo = [m for m in candidates if m.message_id not in done_ids]
    seen = {c["claim_id"] for c in claims}
    if checkpoint is not None:
        checkpoint.parent.mkdir(parents=True, exist_ok=True)
        handle = checkpoint.open("a", encoding="utf-8")
    else:
        handle = None
    completed = len(done_ids)
    try:
        if workers <= 1:
            for msg in todo:
                items = one(msg)
                for item in items:
                    if item["claim_id"] not in seen:
                        seen.add(item["claim_id"])
                        claims.append(item)
                completed += 1
                if handle is not None:
                    handle.write(json.dumps({"message_id": msg.message_id, "claims": items}, ensure_ascii=False) + "\n")
                    handle.flush()
                if completed % 200 == 0:
                    print(f"  … {completed}/{len(candidates)} پیام، {len(claims)} ادعا", flush=True)
        else:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {pool.submit(one, m): m for m in todo}
                for future in as_completed(futures):
                    msg = futures[future]
                    items = future.result()
                    for item in items:
                        if item["claim_id"] not in seen:
                            seen.add(item["claim_id"])
                            claims.append(item)
                    completed += 1
                    if handle is not None:
                        handle.write(json.dumps({"message_id": msg.message_id, "claims": items}, ensure_ascii=False) + "\n")
                        handle.flush()
                    if completed % 200 == 0:
                        print(f"  … {completed}/{len(candidates)} پیام، {len(claims)} ادعا", flush=True)
    finally:
        if handle is not None:
            handle.close()
    return claims


def build_index(claims: list[dict], teacher_model: str, export_name: str) -> dict:
    """گروه‌بندی، تشخیص تعارض و ساخت فهرست قابل مصرف توسط RAG."""
    buckets: dict[str, dict[str, list[dict]]] = defaultdict(lambda: defaultdict(list))
    for claim in claims:
        if not claim.get("professor"):
            continue
        buckets[claim["professor"]][claim["status"]].append(claim)

    profiles: dict[str, dict] = {}
    conflict_count = 0
    for name, groups in buckets.items():
        conflicts = []
        for aspect in ASPECTS:
            pos = [c for c in groups.get("verified", []) if c["aspect"] == aspect and c["polarity"] == "positive"]
            neg = [c for c in groups.get("verified", []) if c["aspect"] == aspect and c["polarity"] == "negative"]
            if pos and neg:
                conflict_count += 1
                for c in pos + neg:
                    c["status"] = "conflicting"
                conflicts.append(
                    {
                        "aspect": aspect,
                        "positive": [c["claim_id"] for c in pos],
                        "negative": [c["claim_id"] for c in neg],
                        "note": "نظرهای معتبر متضاد دربارهٔ این جنبه ثبت شده است؛ کاربر از هر دو سو آگاه شود.",
                    }
                )
        for c in groups.get("verified", []):
            if c["status"] == "conflicting":
                groups["conflicting"].append(c)
        groups["verified"] = [c for c in groups.get("verified", []) if c["status"] == "verified"]
        for key in ("verified", "conflicting", "outdated", "unverified"):
            groups[key].sort(key=lambda c: (-c["confidence"], -int(c["source"]["date"][:4] or 0)))
        profiles[name] = {
            **{key: groups.get(key, []) for key in ("verified", "conflicting", "outdated", "unverified")},
            "conflicts": conflicts,
        }

    return {
        "schema_version": 2,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "teacher_model": teacher_model,
        "source_export": export_name,
        "counts": {
            "claims": len(claims),
            "profiles": len(profiles),
            "conflicts": conflict_count,
            "verified": sum(1 for c in claims if c["status"] == "verified"),
            "conflicting": sum(1 for c in claims if c["status"] == "conflicting"),
            "outdated": sum(1 for c in claims if c["status"] == "outdated"),
            "unverified": sum(1 for c in claims if c["status"] == "unverified"),
        },
        "profiles": profiles,
    }
