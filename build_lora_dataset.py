"""ساخت دیتاست LoRA/SFT کاملاً مستند از شناسنامهٔ تقطیرشده و جدول دروس.

هدف، **حفظ شکل پاسخ و وفاداری به داده** در مدل‌های کوچک (مثلاً gemma3:2b) است،
نه حفظ کردن حقایقِ هر ترم؛ حقایق در RAG باقی می‌مانند.

هر نمونه شامل همان ساختاری است که ربات در زمان پاسخ به مدل می‌دهد:
    system: دستورالعمل کوتاه + [اطلاعات] (خلاصهٔ تقطیرشده / حکم قطعی)
    user:   پرسش دانشجو
    assistant: پاسخ کوتاه فارسی با «نتیجه:» و حداکثر ۳ بولت

همهٔ پاسخ‌ها ازdeep.verify_analysis_text عبور می‌کنند تا ساعت/سال/امتیاز ساختگی
و متن لاتین رد شود. خروجی: lora_dataset.jsonl (با فیلد split: train/val)
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import deep
import distilled
import fallback
from retrieval import DataStore, fa_digits, normalize, short_schedule

SYSTEM = """تو «دستیار انتخاب واحد» دانشگاه هستی. فقط از [اطلاعات] زیر جواب بده.
فارسی بنویس، حداکثر ۳ خط، بدون مقدمه و بدون مارک‌داون.
خط اول با «نتیجه:» شروع شود و مستقیم به سوال جواب دهد؛ بعد حداکثر ۲ بولت با «•».
هیچ ساعت، سال، ظرفیت یا امتیازی از خودت نساز. اگر اطلاعات نبود، بنویس: «این مورد در اطلاعات موجود نیست.»

[اطلاعات]
{context}
"""

PLACEHOLDERS = ("اطلاعات کافی نیست", "توضیح کوتاه", "داده کم")


def real(value) -> bool:
    return bool(value) and isinstance(value, str) and not any(p in value for p in PLACEHOLDERS)


def bullet(text: str, limit: int = 130) -> str:
    t = re.sub(r"\s+", " ", str(text)).strip().rstrip(".")
    return "• " + t[:limit].rstrip() + ("…" if len(t) > limit else "")


def make_example(question: str, context: str, answer: str, source: str, **meta) -> dict | None:
    if not context.strip() or not answer.strip():
        return None
    ok, _ = deep.verify_analysis_text(answer, context)
    if not ok:
        return None
    split = "val" if int(hashlib.sha1(question.encode()).hexdigest()[:8], 16) % 10 == 0 else "train"  # noqa: S324
    return {
        "split": split,
        "source": source,
        "messages": [
            {"role": "system", "content": SYSTEM.format(context=context)},
            {"role": "user", "content": question},
            {"role": "assistant", "content": answer.strip()},
        ],
        **meta,
    }


def professor_examples(store: DataStore) -> list[dict]:
    out: list[dict] = []
    profiles = distilled.load()
    for name, p in profiles.items():
        if not isinstance(p, dict):
            continue
        context = distilled.compact_block([name], max_chars=1800)
        if not context:
            continue
        summary = p.get("summary", "")
        if not real(summary) or "ثبت نشده" in summary or "اطلاعات کافی" in summary:
            continue
        bullets = []
        for key, prefix in (
            ("grading", "نمره‌دهی"),
            ("attendance", "حضور و غیاب"),
            ("teaching", "تدریس"),
            ("exam", "امتحان"),
        ):
            val = p.get(key)
            if real(val) and len(val) < 160:
                bullets.append(bullet(f"{prefix}: {val}"))
        answer = "نتیجه: " + summary.rstrip(".") + "\n" + "\n".join(bullets[:2])
        ex = make_example(
            f"استاد {name} چطور استادی است؟", context, answer, "distilled", professor=name
        )
        if ex:
            out.append(ex)

        # پرسش/پاسخ‌هایی که تقطیرگر ساخته، با همان زمینهٔ فشرده
        for qa in (p.get("qa") or [])[:3]:
            q, a = qa.get("q"), qa.get("a")
            if not q or not a or len(a) < 12 or len(a) > 260:
                continue
            ex = make_example(q, context, "نتیجه: " + a.rstrip("."), "distilled-qa", professor=name)
            if ex:
                out.append(ex)
    return out


def course_examples(store: DataStore) -> list[dict]:
    out: list[dict] = []
    if store.courses is None:
        return out
    names = list(dict.fromkeys(str(x).strip() for x in store.courses["نام درس"] if str(x).strip()))
    for course in names[:40]:
        rows = store.rows_for_course(normalize(course)) or store.rows_matching_name(
            normalize(course)
        )
        if not rows:
            continue
        row_lines = [store.format_course_row(r) for r in rows[:4]]
        context = "### ارائه‌های این ترم\n" + "\n".join(row_lines)
        first = rows[0]
        prof = str(first.get("استاد", "")).strip()
        when = short_schedule(first.get("زمان‌بندی تشکیل کلاس"))
        verdict = f"درس «{course}»"
        if prof:
            verdict += f" با استاد {prof}"
        if when:
            verdict += f"، {when}"
        verdict += " ارائه شده است."
        answer = "نتیجه: " + verdict
        extra = []
        if len(rows) > 1:
            extra.append(bullet(f"{len(rows)} ارائه برای این درس در جدول ثبت شده است."))
        entry = str(first.get("ورودی مجاز به اخذ", "")).strip()
        if entry and not any(w in normalize(entry) for w in ("تمامی", "همه")):
            extra.append(bullet(f"ورودی مجاز: {entry}"))
        if extra:
            answer += "\n" + "\n".join(extra[:2])
        ex = make_example(f"{course} چه زمانی ارائه شده؟", context, answer, "courses")
        if ex:
            out.append(ex)

    # قوانین مجاز بودن ورودی‌ها (از knowledge_base + جدول)
    for course in sorted(store.entry_rules)[:20]:
        years = sorted(store.entry_rules[course])
        for year in years[:2]:
            query = f"آیا {course} برای ورودی {fa_digits(year)} مجاز است؟"
            info = store.eligibility_info(query)
            if not info:
                continue
            context = (
                f"### حکم قطعی بررسی خودکار (این خط درست است، از آن استفاده کن)\n"
                f"{fallback.eligibility_answer(store, info)[:400]}\n\n"
                f"### ارائه‌های این ترم\n"
                + "\n".join(
                    store.format_course_row(r)
                    for r in (info["allowed_rows"] or info["blocked_rows"])[:4]
                )
            )
            verdict = "مجاز است" if info["allowed"] else "مجاز نیست"
            answer = "نتیجه: " + verdict + ". " + info["reason"]
            ex = make_example(query, context, answer, "eligibility")
            if ex:
                out.append(ex)
    return out


def main() -> None:
    root = Path(__file__).resolve().parent
    store = DataStore(str(root))
    examples = professor_examples(store) + course_examples(store)
    # تکراری‌زدایی بر اساس پرسش
    seen: set[str] = set()
    unique = []
    for ex in examples:
        q = ex["messages"][1]["content"]
        if q not in seen:
            seen.add(q)
            unique.append(ex)
    out = root / "lora_dataset.jsonl"
    out.write_text(
        "\n".join(json.dumps(ex, ensure_ascii=False) for ex in unique) + "\n", encoding="utf-8"
    )
    n_train = sum(1 for ex in unique if ex["split"] == "train")
    print(
        f"✅ {len(unique)} نمونه مستند (train: {n_train}, val: {len(unique) - n_train}) "
        f"→ {out.name}"
    )
    by_source: dict[str, int] = {}
    for ex in unique:
        by_source[ex["source"]] = by_source.get(ex["source"], 0) + 1
    print("   منابع:", by_source)


if __name__ == "__main__":
    main()
