"""ساخت لایهٔ دانش مبتنی بر ادعا از اکسپورت چت (همراه بستر مکالمه).

    python build_knowledge.py --export "C:/path/to/result.json" --limit 100  # تست
    python build_knowledge.py --export "C:/path/to/result.json"             # کامل

خروجی:
    claims.jsonl          هر ادعا + منبع/تاریخ/اطمینان/وضعیت
    knowledge_index.json  فهرست گروه‌بندی‌شده و قابل بارگذاری توسط RAG
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from knowledge.claims import TeacherClient, _load_checkpoint, build_index, extract_all, is_candidate
from knowledge.conversation import load_conversation
from update_data import build_matcher, load_courses_professors, load_existing


def load_course_names(root: Path) -> set[str]:
    import xml.etree.ElementTree as ET
    import zipfile

    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(root / "courses.xlsx") as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            root_xml = ET.fromstring(z.read("xl/sharedStrings.xml"))  # noqa: S314
            shared.extend(
                "".join(
                    t.text or ""
                    for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")
                )
                for si in root_xml.findall("m:si", ns)
            )
        sheet = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))  # noqa: S314
        rows = []
        for row in sheet.findall(".//m:sheetData/m:row", ns):
            vals = []
            for cell in row.findall("m:c", ns):
                v = cell.find("m:v", ns)
                if cell.get("t") == "s" and v is not None:
                    vals.append(shared[int(v.text)])
                elif v is not None:
                    vals.append(v.text or "")
                else:
                    vals.append("")
            rows.append(vals)
    if not rows:
        return set()
    col = next((i for i, h in enumerate(rows[0]) if "نام درس" in h), None)
    return (
        {r[col].strip() for r in rows[1:] if col is not None and len(r) > col and r[col].strip()}
        if col is not None
        else set()
    )


def load_form_professors(export_path: str) -> set[str]:
    """نام استادهایی که فقط در فرم‌های استادشناسی داخل چت آمده‌اند (خارج از فهرست رسمی)."""
    import re

    from knowledge.conversation import text_of

    names: set[str] = set()
    with Path(export_path).open(encoding="utf-8") as handle:
        data = json.load(handle)
    for msg in data.get("messages", []):
        text = text_of(msg).replace("\u200d", "").strip()
        if not text.startswith("🧑🏫"):
            continue
        tail = text[3:].split("\n")[0]
        name = re.split(r"[📚🏫🎓📒📖🔹📍✨®]|  ", tail)[0].strip()
        name = re.sub(r"^استاد\s+", "", name).strip()
        if 3 <= len(name) <= 45:
            names.add(name)
    return names


def _write_outputs(root: Path, claims: list[dict], index: dict) -> None:
    def atomic_write(path: Path, content: str) -> None:
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(content, encoding="utf-8")
        tmp.replace(path)

    atomic_write(
        root / "claims.jsonl", "\n".join(json.dumps(c, ensure_ascii=False) for c in claims) + "\n"
    )
    atomic_write(
        root / "knowledge_index.json", json.dumps(index, ensure_ascii=False, indent=1) + "\n"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--export", required=True)
    parser.add_argument("--teacher", default="qwen3.5:4b")
    parser.add_argument("--host", default="http://127.0.0.1:11434")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument(
        "--workers", type=int, default=1, help="تعداد کارگر؛ با OLLAMA_NUM_PARALLEL هماهنگ کن"
    )
    parser.add_argument(
        "--checkpoint", default="claims_checkpoint.jsonl", help="فایل پیشرفت برای ادامه پس از توقف"
    )
    parser.add_argument(
        "--fresh", action="store_true", help="نادیده گرفتن پیشرفت قبلی و شروع دوباره"
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument(
        "--from-checkpoint",
        action="store_true",
        help="فقط فهرست دانش را از پیشرفت ذخیره‌شده بساز (بدون فراخوانی مدل)",
    )
    args = parser.parse_args()

    root = Path(__file__).resolve().parent
    started = time.time()
    print("[۱] بازسازی مکالمات و ناشناس‌سازی…")
    messages = load_conversation(args.export)
    print(f"    {len(messages)} پیام ناشناس‌سازی‌شده ({round(time.time() - started)}s)")

    names = [n for n, _ in load_existing(root / "professors.txt")]
    names += [n for n in load_courses_professors(root / "courses.xlsx") if n not in names]
    names += [n for n in sorted(load_form_professors(args.export)) if n not in names]
    keys = build_matcher(names)
    known_names = set(names)
    known_courses = load_course_names(root)
    candidates = [m for m in messages if is_candidate(m, known_names, keys)]
    print(f"[۲] نامزدهای حاوی اطلاعات استاد/درس: {len(candidates)}")
    if args.dry_run:
        return

    checkpoint = None if args.dry_run or args.checkpoint == "-" else (root / args.checkpoint)
    if args.from_checkpoint:
        if checkpoint is None:
            raise SystemExit("--from-checkpoint نیاز به فایل checkpoint دارد")
        _, claims = _load_checkpoint(checkpoint)
        index = build_index(claims, args.teacher, Path(args.export).name)
        _write_outputs(root, claims, index)
        print(f"[۳] ✅ فهرست از checkpoint: {index['counts']}")
        return

    teacher = TeacherClient(args.teacher, args.host)
    print(f"[۳] استخراج ادعا با {teacher.model}…")
    claims = extract_all(
        messages,
        teacher,
        keys,
        known_names,
        known_courses,
        limit=args.limit or None,
        workers=args.workers,
        checkpoint=checkpoint,
        fresh=args.fresh,
    )
    index = build_index(claims, teacher.model, Path(args.export).name)

    _write_outputs(root, claims, index)
    print(f"[۴] ✅ {index['counts']}")
    print(
        f"    teacher: {teacher.calls} calls, {teacher.tokens} tokens, "
        f"{round(teacher.latency_s)}s؛ کل: {round(time.time() - started)}s"
    )


if __name__ == "__main__":
    main()
