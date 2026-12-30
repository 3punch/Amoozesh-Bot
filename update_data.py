"""آپدیت دیتای شناسنامه استادها از اکسپورت چت تلگرام + جدول دروس.

این اسکریپت **مرحله‌ی قطعی (بدون مدل)** است:
  ۱) شناسنامه‌های فعلي professors.txt را کامل حفظ می‌کند (هیچ نظری حذف نمی‌شود).
  ۲) پیام‌های result.json (گروه دانشجویان) و result1.json (کانال استادشناسی)
     را می‌خواند، استاد را با تطبیق واژه‌به‌واژه پیدا می‌کند، اسپم/لینک/پرسش
     خالی/فهرست لینک را فیلتر می‌کند و نظرات تازه را به شناسنامه‌ها اضافه می‌کند.
  ۳) خروجی دقیقاً همان قالبی است که retrieval.py و data_validator.py می‌خواهند.
  ۴) نامزدهای پاک‌شده را برای مرحله‌ی تقطیر با مدل در professors_candidates.json
     می‌نویسد (این فایل برای ران‌تایم لازم نیست).

استفاده:
    python update_data.py --export "C:/path/to/result.json" [--extra result1.json]
"""

from __future__ import annotations

import argparse
import json
import re
import xml.etree.ElementTree as ET
import zipfile
from collections import defaultdict
from pathlib import Path

DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")
LINK_RE = re.compile(r"(?:https?://|t\.me/)\S+")
HEADER_RE = re.compile(r"^===\s*شناسنامه استاد:\s*(.+?)\s*===\s*$", re.MULTILINE)
PARTICLES = {"زاده", "پور", "خان", "آقا", "سید", "میر", "مال", "کهنه", "قزل", "پرچکلائی"}
PROMO_RE = re.compile(
    r"برای ارسال فرم|@tahqiqat_bot|@unni_news|@ostad_tnb|کانال استاد شناسی|ربات زیر استفاده"
)
DAY_NAMES = ("یکشنبه", "سه شنبه", "چهارشنبه", "پنجشنبه", "دوشنبه", "شنبه", "جمعه")
TIME_RE = re.compile(r"\d{1,2}:\d{2}")

OPINION_MARKERS = (
    "نمره",
    "حضور",
    "غیاب",
    "امتحان",
    "میانترم",
    "میان‌ترم",
    "جزوه",
    "تدریس",
    "اکی",
    "اوکی",
    "عالی",
    "خوب",
    "بد ",
    "افتضاح",
    "پاس",
    "سخت",
    "راحت",
    "پیشنهاد",
    "منصف",
    "سختگیر",
    "تجربه",
    "داشتم",
    "برداشتم",
    "نمره‌دهی",
    "تصحیح",
    "سوال",
    "تست",
    "تشریحی",
    "ارفاق",
    "دست باز",
    "داغون",
    "علیه",
    "قوی",
    "ضعیف",
    "مسلط",
    "توضیح",
    "کلاس",
    "خوبه",
    "بده",
)
QUESTION_MARKERS = ("؟", "?", "چجور", "چطور", "چیه", "میدونه", "می‌دونه", "کسی", "داره", "آیا")

MAX_NEW_PER_PROF = 45
MAX_TOTAL_PER_PROF = 80


def normalize(text) -> str:
    if text is None:
        return ""
    t = str(text).translate(DIGITS)
    t = t.replace("ي", "ی").replace("ك", "ک").replace("\u200c", " ").replace("\u200f", " ")
    t = t.replace("آ", "ا").replace("أ", "ا").replace("إ", "ا")
    t = re.sub(r"[^\w\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip().lower()


def text_from_message(msg: dict) -> str:
    value = msg.get("text", "")
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


def clean_message(text: str) -> str:
    t = PROMO_RE.split(text)[0]
    t = LINK_RE.sub("", t)
    t = re.sub(r"[📣🤖🔗🆔]+\s*$", "", t)
    t = re.sub(r"[-–—=]{3,}", " ", t)
    t = re.sub(r"\s{2,}", " ", t).strip()
    return t


def load_courses_professors(path: Path) -> list[str]:
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            root = ET.fromstring(z.read("xl/sharedStrings.xml"))  # noqa: S314
            shared.extend(
                "".join(
                    t.text or ""
                    for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")
                )
                for si in root.findall("m:si", ns)
            )
        sheet = ET.fromstring(z.read("xl/worksheets/sheet1.xml"))  # noqa: S314
        rows = []
        for row in sheet.findall(".//m:sheetData/m:row", ns):
            vals = []
            for cell in row.findall("m:c", ns):
                v = cell.find("m:v", ns)
                inline = cell.find("m:is", ns)
                if cell.get("t") == "s" and v is not None:
                    val = shared[int(v.text)]
                elif inline is not None:
                    val = "".join(
                        t.text or ""
                        for t in inline.iter(
                            "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t"
                        )
                    )
                elif v is not None:
                    val = v.text or ""
                else:
                    val = ""
                vals.append(val)
            rows.append(vals)
    if not rows:
        return []
    header = [str(c).strip() for c in rows[0]]
    col = next((i for i, h in enumerate(header) if "استاد" in h or "مدرس" in h), None)
    if col is None:
        return []
    names = []
    for row in rows[1:]:
        if len(row) > col:
            name = str(row[col]).strip()
            if name and name != "نامشخص" and name not in names:
                names.append(name)
    return names


def load_existing(path: Path) -> list[tuple[str, list[str]]]:
    if not path.is_file():
        return []
    raw = path.read_text(encoding="utf-8")
    hits = list(HEADER_RE.finditer(raw))
    out: list[tuple[str, list[str]]] = []
    for i, m in enumerate(hits):
        end = hits[i + 1].start() if i + 1 < len(hits) else len(raw)
        body = raw[m.end() : end]
        comments = []
        for line in body.splitlines():
            mm = re.match(r"^\s*\d+\.\s*(.*)$", line)
            text = (mm.group(1) if mm else line).strip()
            if text and text != "=" * 40 and not text.startswith("تعداد نظرات:"):
                comments.append(text)
        out.append((m.group(1).strip(), comments))
    return out


def is_noise(text: str) -> bool:
    if len(text) < 15:
        return True
    links = LINK_RE.findall(text)
    if len(links) >= 2:
        return True
    if links and len(re.findall(r"\w+", LINK_RE.sub(" ", text))) < 12:
        return True
    stripped = LINK_RE.sub(" ", text)
    if sum(1 for d in DAY_NAMES if d in stripped) >= 3 and len(TIME_RE.findall(stripped)) >= 3:
        return True
    t = text.lower()
    has_opinion = any(m in t for m in OPINION_MARKERS)
    has_question = any(m in t for m in QUESTION_MARKERS)
    if has_question and not has_opinion:
        return True
    if len(links) >= 1 and not has_opinion:
        return True
    return False


def build_matcher(names: list[str]):
    """واژه‌به‌واژه + نام خانوادگی یکتا، بدون چسبیدن به اجزای مشترک."""
    entries = []
    for name in names:
        norm = normalize(name)
        tokens = norm.split()
        if not tokens:
            continue
        entries.append({"name": name, "norm": norm, "tokens": tokens, "surname": tokens[-1]})
    surname_owners = defaultdict(int)
    for e in entries:
        if len(e["surname"]) >= 4 and e["surname"] not in PARTICLES:
            surname_owners[e["surname"]] += 1
    # نام کامل و نام خانوادگی یکتا را آماده کن
    keys = []
    for e in entries:
        keys.extend(
            (" ".join(e["tokens"][-size:]), e["name"])
            for size in (min(4, len(e["tokens"])), min(3, len(e["tokens"])), 2)
            if size >= 2
        )
        if surname_owners.get(e["surname"]) == 1 and e["surname"] not in PARTICLES:
            keys.append((e["surname"], e["name"]))
    keys = sorted(set(keys), key=lambda kv: -len(kv[0].split()))
    return keys


def match_professors(text_norm: str, keys: list[tuple[str, str]]) -> list[str]:
    tokens = text_norm.split()
    found: list[str] = []
    for key, name in keys:
        needle = key.split()
        width = len(needle)
        for start in range(len(tokens) - width + 1):
            if tokens[start : start + width] == needle:
                if name not in found:
                    found.append(name)
                break
    return found


def score_comment(text: str, date: str = "") -> int:
    t = text.lower()
    pts = sum(2 for m in OPINION_MARKERS if m in t and m.strip())
    if any(qm in t for qm in QUESTION_MARKERS):
        pts -= 4
    if "🧑‍🏫" in text or "ارزیابی دانشجو از 1 تا 10" in text:
        pts += 60
    if len(t) > 40:
        pts += 2
    if re.search(r"\b\d{1,2}\s*از\s*10\b", t):
        pts += 6
    if date.startswith("2026"):
        pts += 3
    elif date.startswith("2025"):
        pts += 1
    return pts


def dedupe_key(text: str) -> str:
    return normalize(text)[:100]


def collect_candidates(
    path: Path,
    keys: list[tuple[str, str]],
    known_names: set[str],
    courses_names: set[str],
) -> dict[str, list[dict]]:
    with path.open(encoding="utf-8") as f:
        data = json.load(f)
    candidates: dict[str, list[dict]] = defaultdict(list)
    seen: dict[str, set[str]] = defaultdict(set)
    for msg in data.get("messages", []):
        if msg.get("type") != "message":
            continue
        raw = text_from_message(msg)
        if len(raw.strip()) < 15:
            continue
        cleaned = clean_message(raw).replace("\n", " ")
        if is_noise(cleaned):
            continue
        norm = normalize(cleaned)
        matched = match_professors(norm, keys)
        if not matched or len(matched) > 2:
            continue
        # فقط اساتیدی که در شناسنامه یا جدول دروس هستند
        matched = [m for m in matched if m in known_names or m in courses_names]
        if not matched:
            continue
        date = str(msg.get("date", ""))[:10]
        for name in matched:
            key = dedupe_key(cleaned)
            if key in seen[name]:
                continue
            seen[name].add(key)
            candidates[name].append(
                {
                    "text": cleaned,
                    "date": date,
                    "score": score_comment(cleaned, date),
                    "source": path.name,
                }
            )
    return candidates


def write_profiles(path: Path, profiles: list[tuple[str, list[str]]]) -> None:
    parts = []
    for name, comments in profiles:
        parts.append(f"=== شناسنامه استاد: {name} ===\nتعداد نظرات: {len(comments)}")
        for i, comment in enumerate(comments, 1):
            parts.append(f"{i}. {comment}")
        parts.append("\n" + "=" * 40 + "\n")
    path.write_text("\n".join(parts).rstrip() + "\n", encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=".", help="ریشه‌ی ریپو")
    parser.add_argument("--export", required=True, help="مسیر result.json جدید")
    parser.add_argument(
        "--extra", nargs="*", default=[], help="اکسپورت‌های قدیمی‌تر مانند result1.json"
    )
    args = parser.parse_args()

    root = Path(args.root)
    existing = load_existing(root / "professors.txt")
    courses_names = set(load_courses_professors(root / "courses.xlsx"))
    all_names = [name for name, _ in existing] + sorted(courses_names - {n for n, _ in existing})

    keys = build_matcher(all_names)
    known_names = {n for n, _ in existing}
    all_candidates: dict[str, list[dict]] = defaultdict(list)
    for export_path in [Path(args.export)] + [Path(p) for p in args.extra]:
        if not export_path.is_file():
            print(f"⚠️ فایل یافت نشد: {export_path}")
            continue
        part = collect_candidates(export_path, keys, known_names, courses_names)
        for name, items in part.items():
            all_candidates[name].extend(items)

    profiles: list[tuple[str, list[str]]] = []
    total_added = 0
    for name, old_comments in existing:
        existing_keys = {dedupe_key(c) for c in old_comments}
        fresh = [
            c for c in all_candidates.get(name, []) if dedupe_key(c["text"]) not in existing_keys
        ]
        fresh.sort(key=lambda item: (-item["score"], -int(item["date"][:4] or 0)))
        added = [c["text"] for c in fresh[:MAX_NEW_PER_PROF]]
        total_added += len(added)
        merged = old_comments + added
        if len(merged) > MAX_TOTAL_PER_PROF:
            merged = old_comments[: MAX_TOTAL_PER_PROF - len(added)] + added
        profiles.append((name, merged))

    existing_set = {n for n, _ in existing}
    for name in sorted(courses_names - existing_set):
        fresh = sorted(
            all_candidates.get(name, []),
            key=lambda item: (-item["score"], -int(item["date"][:4] or 0)),
        )
        added = [c["text"] for c in fresh[:MAX_NEW_PER_PROF]]
        if len(added) >= 3:
            profiles.append((name, added))
            total_added += len(added)

    write_profiles(root / "professors.txt", profiles)
    # نامزدها برای مرحله‌ی تقطیر (ران‌تایم از این فایل استفاده نمی‌کند)
    candidate_file = root / "professors_candidates.json"
    compact = {
        name: [
            {"text": c["text"], "date": c["date"], "score": c["score"], "source": c["source"]}
            for c in sorted(items, key=lambda x: (-x["score"], -int(x["date"][:4] or 0)))[
                :MAX_NEW_PER_PROF
            ]
        ]
        for name, items in all_candidates.items()
    }
    candidate_file.write_text(json.dumps(compact, ensure_ascii=False, indent=1), encoding="utf-8")

    total_comments = sum(len(comments) for _, comments in profiles)
    print(
        f"✅ {len(profiles)} شناسنامه، {total_comments} نظر "
        f"({total_added} نظر تازه از اکسپورت اضافه شد)."
    )
    print(f"✅ نامزدهای تقطیر: {candidate_file} ({len(compact)} استاد)")


if __name__ == "__main__":
    main()
