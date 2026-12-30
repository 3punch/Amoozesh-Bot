"""مقایسهٔ مدل‌های استخراج ادعا روی مجموعهٔ ثابت بستر مکالمهٔ فارسی.

    python benchmark/teacher_bench.py --host http://127.0.0.1:11435
    python benchmark/teacher_bench.py --models qwen3.5:4b jingyaogong/minimind-3:latest

معیارها: صحت JSON، کیفیت فارسی، دقت استاد/جنبه/قطبیت/منبع، جلوگیری از توهم عددی،
ناشناس‌سازی، تأخیر و تعداد توکن. هیچ دیتای خامی به خارج از ماشین فرستاده نمی‌شود.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from knowledge.anonymize import has_pii
from knowledge.claims import TeacherClient, _canon_entity, validate_claim
from knowledge.conversation import context_block, load_conversation
from update_data import build_matcher, load_courses_professors, load_existing

ROOT = Path(__file__).resolve().parent.parent
GOLDEN = Path(__file__).resolve().parent / "teacher_golden.json"
FA_RE = re.compile(r"[\u0600-\u06FF]")
LATIN_RE = re.compile(r"[A-Za-z]{2,}")
NUM_RE = re.compile(r"\b\d{1,4}\b")
DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def persian_ratio(text: str) -> float:
    letters = re.findall(r"[\u0600-\u06FFA-Za-z]", text)
    return len(FA_RE.findall(text)) / max(len(letters), 1)


def score_model(
    name: str,
    blocks: dict[int, str],
    items: list[dict],
    known_names: set[str],
    known_courses: set[str],
    host: str,
) -> dict:
    client = TeacherClient(name, host, timeout=120, max_tokens=700)
    rows: list[dict] = []
    started = time.time()
    for item in items:
        mid = item["message_id"]
        block = blocks[mid]
        t0 = time.time()
        try:
            raw = client.extract(block)
            ok_json = True
        except Exception as exc:
            raw = []
            ok_json = False
            rows.append({"id": item["id"], "json": False, "error": str(exc)[:120], "elapsed": time.time() - t0})
            continue
        ctx_ascii = block.translate(DIGITS)
        claims = [
            c
            for r in raw
            if (c := validate_claim(r, None, block, known_names, known_courses)) is not None
        ]
        if item["expect_empty"]:
            hit = not claims
            detail = "empty_ok" if hit else f"should_be_empty({len(claims)})"
        else:
            hit = any(
                c["professor"] == _canon_entity(item["professor"], known_names)
                or (item["must_mention"] and any(m in c["claim"] for m in item["must_mention"]))
                for c in claims
            )
            detail = "professor_ok" if hit else "professor_miss"
        aspects = [c["aspect"] for c in claims if c["aspect"] == item["aspect"]] if not item["expect_empty"] else []
        polarities = [c["polarity"] for c in claims if c["polarity"] == item["polarity"]] if not item["expect_empty"] else []
        evidences = [c["evidence"] for c in claims if c["evidence"] == item["evidence"]] if not item["expect_empty"] else []
        fabricated = sum(1 for c in claims for n in set(NUM_RE.findall(c["claim"].translate(DIGITS))) if n not in ctx_ascii)
        pii = sum(1 for c in claims if has_pii(c["claim"]))
        joined = " ".join(c["claim"] for c in claims)
        rows.append(
            {
                "id": item["id"],
                "json": ok_json,
                "claims": len(claims),
                "hit": hit,
                "detail": detail,
                "aspect": bool(aspects),
                "polarity": bool(polarities),
                "evidence": bool(evidences),
                "persian": round(persian_ratio(joined), 2) if joined else 0.0,
                "latin": bool(LATIN_RE.search(joined)) if joined else False,
                "fabricated_numbers": fabricated,
                "pii": pii,
                "elapsed": round(time.time() - t0, 2),
            }
        )
    n = max(len(items), 1)
    non_empty = [r for r in rows if not next(i["expect_empty"] for i in items if i["id"] == r["id"])]
    empty = [r for r in rows if next(i["expect_empty"] for i in items if i["id"] == r["id"])]
    metrics = {
        "model": name,
        "json_rate": round(sum(r.get("json", False) for r in rows) / n, 3),
        "recall": round(sum(r.get("hit", False) for r in non_empty) / max(len(non_empty), 1), 3),
        "empty_precision": round(sum(r.get("hit", False) for r in empty) / max(len(empty), 1), 3),
        "aspect_acc": round(sum(r.get("aspect", False) for r in non_empty) / max(len(non_empty), 1), 3),
        "polarity_acc": round(sum(r.get("polarity", False) for r in non_empty) / max(len(non_empty), 1), 3),
        "evidence_acc": round(sum(r.get("evidence", False) for r in non_empty) / max(len(non_empty), 1), 3),
        "persian_ratio": round(sum(r.get("persian", 0) for r in non_empty if r.get("claims")) / max(sum(1 for r in non_empty if r.get("claims")), 1), 3),
        "fabricated_numbers": sum(r.get("fabricated_numbers", 0) for r in rows),
        "pii_leaks": sum(r.get("pii", 0) for r in rows),
        "tokens": client.tokens,
        "avg_latency_s": round(client.latency_s / n, 2),
        "total_s": round(time.time() - started, 1),
        "overall": 0.0,
    }
    metrics["overall"] = round(
        0.25 * metrics["recall"]
        + 0.15 * metrics["empty_precision"]
        + 0.15 * metrics["aspect_acc"]
        + 0.10 * metrics["polarity_acc"]
        + 0.10 * metrics["evidence_acc"]
        + 0.15 * metrics["persian_ratio"]
        - 0.05 * min(metrics["fabricated_numbers"], 4) / 4
        - 0.05 * min(metrics["pii_leaks"], 4) / 4,
        3,
    )
    return {"metrics": metrics, "rows": rows}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", default=r"C:/Users/goatt/Downloads/Telegram Desktop/ChatExport_2026-12-30/result.json")
    parser.add_argument("--host", default="http://127.0.0.1:11434")
    parser.add_argument("--models", nargs="+", default=["qwen3.5:4b", "jingyaogong/minimind-3:latest", "jingyaogong/minimind-3-moe:latest"])
    parser.add_argument("--out", default=str(ROOT / "benchmark/teacher_results.json"))
    args = parser.parse_args()

    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    items = golden["items"]
    msgs = load_conversation(args.export)
    by_id = {m.message_id: m for m in msgs}
    blocks = {i["message_id"]: context_block(by_id[i["message_id"]]) for i in items if i["message_id"] in by_id}
    missing = [i["message_id"] for i in items if i["message_id"] not in blocks]
    if missing:
        raise SystemExit(f"پیام‌های یافت‌نشده در اکسپورت: {missing}")

    from build_knowledge import load_course_names, load_form_professors

    names = [n for n, _ in load_existing(ROOT / "professors.txt")]
    names += [n for n in load_courses_professors(ROOT / "courses.xlsx") if n not in names]
    names += [n for n in sorted(load_form_professors(args.export)) if n not in names]
    keys = build_matcher(names)
    known_names = set(names)
    known_courses = load_course_names(ROOT)

    results = []
    for model in args.models:
        print(f"🧪 {model} …", flush=True)
        r = score_model(model, blocks, items, known_names, known_courses, args.host)
        results.append(r)
        print("   ", json.dumps(r["metrics"], ensure_ascii=False), flush=True)
    payload = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "golden": str(GOLDEN.name),
        "cases": len(items),
        "results": results,
    }
    Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    print("📄", args.out)


if __name__ == "__main__":
    main()
