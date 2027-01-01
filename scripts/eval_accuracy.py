"""ارزیابی دقت روی مجموعه‌ی طلایی ساختگی (eval/accuracy_golden.json).

چهار بُعد برای هر پرسش سنجیده می‌شود:
    factual_correctness   پاسخ با انتظارها (بود/نبود عبارت‌ها، ok) هم‌خوان است
    evidence_relevance    زمینه فقط شاهد مرتبط دارد (بود/نبود عبارت‌ها)
    unsupported_claims    مدل وقتی شاهد نیست فراخوانی نمی‌شود؛ ادعای ساختگی رد می‌شود
    abstention            مسیر پاسخ (خودداری/روشن‌سازی/ساختاریافته/مدل) درست است

حالت پیش‌فرض «stub» یک مدل استخراجیِ قطعی است که فقط قرارداد پرامپت را دنبال
می‌کند؛ این حالت تضمین‌های خط لوله را می‌سنجد، نه کیفیت مدل واقعی. برای سنجش
مدل واقعی روی رانر تولید:  python scripts/eval_accuracy.py --provider local

کد خروج ۰ = همه‌ی موارد.pass، وگرنه ۱. هیچ داده‌ی واقعی دانشجو استفاده نمی‌شود.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import deep  # noqa: E402
import distilled  # noqa: E402
import pandas as pd  # noqa: E402
import prompts  # noqa: E402
from knowledge import rag  # noqa: E402
from retrieval import DataStore  # noqa: E402

GOLDEN = ROOT / "eval" / "accuracy_golden.json"
ABSTENTION_MARKER = "اطلاعات مطمئنی در آرشیو ندارم"


def build_synthetic_store(data: dict, tmp: Path) -> DataStore:
    """فایل‌های داده‌ی ساختگی را می‌نویسد و DataStore می‌سازد (بدون دیتای واقعی)."""
    prof_lines = []
    for name, comments in data["professors"].items():
        prof_lines.append(f"=== شناسنامه استاد: {name} ===")
        for i, comment in enumerate(comments, 1):
            prof_lines.append(f"{i}. {comment}")
        prof_lines.append("")
    (tmp / "professors.txt").write_text("\n".join(prof_lines), encoding="utf-8")
    (tmp / "knowledge_base.txt").write_text(data["knowledge_base"], encoding="utf-8")

    columns = [
        "ردیف",
        "کد درس",
        "نام درس",
        "استاد",
        "زمان‌بندی تشکیل کلاس",
        "ورودی مجاز به اخذ",
        "کد ارائه کلاس درس",
        "نوع درس",
        "تعداد واحد نظری",
        "تعداد واحد عملی",
        "پیشنیاز درس",
        "حداکثر ظرفیت",
        "مکان برگزاری کلاس",
        "زمان امتحان",
        "مقطع ارائه درس",
    ]
    rows = []
    for i, course in enumerate(data["courses"], 1):
        row = dict.fromkeys(columns, "")
        row["ردیف"] = i
        row.update(course)
        rows.append(row)
    pd.DataFrame(rows, columns=columns).to_excel(tmp / "courses.xlsx", index=False)

    index_path = tmp / "knowledge_index.json"
    index_path.write_text(json.dumps(data["claims_index"], ensure_ascii=False), encoding="utf-8")
    # لایه‌های دانش را به داده‌ی ساختگی وصل کن (نه فایل‌های واقعی مخزن).
    rag.DEFAULT_PATH = index_path
    rag._CACHE.update({"path": None, "mtime": None, "data": None})
    distilled.PATH = tmp / "no_distilled.json"
    distilled.CACHE = None
    return DataStore(str(tmp))


class ExtractiveStub:
    """مدل قطعیِ استخراجی: فقط از شواهد زمینه جواب می‌دهد (قرارداد پرامپت).

    این مدل واقعی نیست؛ برای سنجش تضمین‌های خط لوله به کار می‌رود.
    """

    def __init__(self) -> None:
        self.subject = ""
        self.override: str | None = None
        self.calls = 0

    def __call__(self, provider: str, messages: list[dict]) -> str:
        self.calls += 1
        if self.override is not None:
            return self.override
        context = messages[0]["content"].split("[متن]", 1)[-1]
        verdict = re.search(r"«(.+?)» برای ورودی (\d+): (مجاز است|مجاز نیست)", context)
        if verdict:
            return (
                f"نتیجه: «{verdict.group(1)}» برای ورودی {verdict.group(2)} "
                f"{verdict.group(3)}.\n• این حکم از بررسی خودکار دانش‌نامه است."
            )
        conflict = next((ln for ln in context.splitlines() if ln.startswith("⚠️ تعارض")), None)
        if conflict:
            pair = re.search(r"\[مثبت [^\]]*\] (.*?) در برابر \[منفی [^\]]*\] (.*)$", conflict)
            counts = re.search(r"\((\d+) گزارش مثبت در برابر (\d+) گزارش منفی\)", conflict)
            pos = pair.group(1) if pair else "گزارش مثبت"
            neg = pair.group(2) if pair else "گزارش منفی"
            tally = (
                f"\n• {counts.group(1)} گزارش مثبت در برابر {counts.group(2)} گزارش منفی ثبت شده."
                if counts
                else ""
            )
            return (
                f"نتیجه: گزارش‌های دانشجویان درباره‌ی {self.subject} متضاد است.\n"
                f"• بعضی می‌گویند {pos}.\n• بعضی دیگر می‌گویند {neg}.{tally}"
            )
        claim = next((ln for ln in context.splitlines() if ln.startswith("• [")), None)
        if claim:
            text = claim.split("] ", 1)[-1]
            return f"نتیجه: درباره‌ی {self.subject}: {text}.\n• گزارش مستند دانشجویی در آرشیو ثبت شده است."
        return prompts.ABSTENTION_LINE + "\n• گزارش تأییدشده‌ای برای این جنبه ثبت نشده است."


def route_of(result: dict) -> str:
    for flag in ("abstained", "clarification", "structured", "no_data"):
        if result.get(flag):
            return flag
    return "model" if result.get("ok") else "rejected"


def resolve_query(case: dict, store: DataStore) -> str:
    prior = case.get("prior_query")
    if not prior:
        return case["query"]
    names = deep._names_in_query(store, prior)
    last_name = names[0] if names else None
    ref = deep.followup_reference(
        store, case["query"], last_name, time.time() if last_name else None
    )
    return f"درباره‌ی استاد {ref}: {case['query']}" if ref else case["query"]


def score_case(case: dict, result: dict, context: str) -> dict:
    expect = case.get("expect", {})
    answer = (result.get("text") or "").strip()
    route = route_of(result)
    ok_match = result.get("ok", False) == expect.get("ok", True)
    contains = all(c in answer for c in expect.get("answer_contains", []))
    absent = all(c not in answer for c in expect.get("answer_not_contains", []))
    reason_ok = all(r in (result.get("reason") or "") for r in expect.get("reason_contains", []))
    ctx_has = all(c in context for c in expect.get("context_contains", []))
    ctx_absent = all(c not in context for c in expect.get("context_not_contains", []))
    called_match = result.get("model_called", True) == expect.get("model_called", True)
    no_model_when_unsupported = route not in (
        "abstained",
        "clarification",
        "structured",
        "no_data",
    ) or not result.get("model_called", True)
    return {
        "factual_correctness": ok_match and contains and absent and reason_ok,
        "evidence_relevance": ctx_has and ctx_absent,
        "unsupported_claims": called_match and no_model_when_unsupported,
        "abstention": route == expect.get("route", "model"),
        "route": route,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="ارزیابی دقت روی مجموعه‌ی طلایی ساختگی")
    parser.add_argument("--provider", choices=["stub", "local", "api"], default="stub")
    parser.add_argument("--json", help="نوشتن نتیجه‌ی کامل در فایل JSON")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    data = json.loads(GOLDEN.read_text(encoding="utf-8"))
    items = data["items"][: args.limit] if args.limit else data["items"]

    stub = ExtractiveStub()
    if args.provider == "stub":
        deep._generate = stub  # مدل استخراجی قطعی به‌جای Ollama

    dims = ["factual_correctness", "evidence_relevance", "unsupported_claims", "abstention"]
    totals = dict.fromkeys(dims, 0)
    rows = []
    with tempfile.TemporaryDirectory() as td:
        store = build_synthetic_store(data["synthetic"], Path(td))
        for case in items:
            stub.subject = case.get("subject", "")
            stub.override = case.get("stub_reply")
            stub.calls = 0
            query = resolve_query(case, store)
            provider = "local" if args.provider == "stub" else args.provider
            result = deep.analyze(store, query, provider=provider)
            context, _meta = deep.build_deep_context(store, query)
            scores = score_case(case, result, context)
            passed = all(scores[d] for d in dims)
            for d in dims:
                totals[d] += int(scores[d])
            rows.append({"id": case["id"], "kind": case["kind"], "passed": passed, **scores})
            mark = "✅" if passed else "❌"
            failed = [d for d in dims if not scores[d]]
            print(
                f"{mark} {case['id']:38s} route={scores['route']:13s} "
                + ("" if passed else f"failed={failed} reason={result.get('reason')}")
            )

    n = len(items)
    print("\n— جمع‌بندی (هر بُعد) —")
    for d in dims:
        print(f"  {d:22s} {totals[d]}/{n}")
    overall = sum(r["passed"] for r in rows)
    print(f"  {'overall':22s} {overall}/{n}")
    if args.provider == "stub":
        print("\nℹ️ حالت stub: تضمین‌های خط لوله سنجیده شد، نه کیفیت مدل واقعی.")
        print("   برای مدل واقعی: python scripts/eval_accuracy.py --provider local")

    if args.json:
        Path(args.json).write_text(
            json.dumps(
                {
                    "provider": args.provider,
                    "totals": totals,
                    "n": n,
                    "overall": overall,
                    "rows": rows,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
    return 0 if overall == n else 1


if __name__ == "__main__":
    raise SystemExit(main())
