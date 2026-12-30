"""تقطیر آفلاین نظرات دانشجویان با یک مدل محلی قوی (پیش‌فرض: qwen3.5:4b).

این اسکریپت **هنگام به‌روزرسانی دیتا** اجرا می‌شود، نه هنگام پاسخ به کاربر.
ورودی: professors_candidates.json (یا professors.txt) + courses.xlsx
خروجی: distilled_professors.json — شناسنامه‌ی فشرده، ساختاریافته و قابل استناد
برای مدل‌های کوچک (مثلاً gemma3:2b) و پاسخ‌های قطعی.

نمونه اجرا:
    OLLAMA_HOST=http://127.0.0.1:11435 MODEL_NAME=qwen3.5:4b python distill.py
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import requests

OLLAMA_HOST = os.getenv("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
MODEL_NAME = os.getenv("MODEL_NAME", "qwen3.5:4b")
NUM_CTX = int(os.getenv("DISTILL_NUM_CTX", "8192"))
MAX_TOKENS = int(os.getenv("DISTILL_MAX_TOKENS", "1600"))
TIMEOUT = int(os.getenv("DISTILL_TIMEOUT", "300"))

SYSTEM = """تو یک پردازشگر دیتای فارسی برای ربات انتخاب واحد دانشگاه هستی.
از «نظرات دانشجویان» فقط حقایقی را استخراج کن که در همان متن آمده است.
قواعد قطعی:
- هرگز عدد، ساعت، ترم، نام درس یا امتیازی نساز؛ فقط آنچه در متن هست.
- لحن خودمانی، کنایه و شوخی را بفهم («موجب سلامتیست» یعنی برندار، «تاس میندازه» یعنی سوال شانسی).
- اگر پیام دربارهٔ استاد دیگری است یا نظر واقعی نیست (فهرست لینک، بحث ربات، سوال بدون تجربه)، نادیده بگیر.
- خروجی **فقط** یک JSON معتبر بدون مقدمه، بدون مارک‌داون و بدون توضیح اضافه باشد.
- رشته‌ها کوتاه و فارسی باشند؛ آیتم‌های ناشناس را «اطلاعات کافی نیست» بگذار.

قالب دقیق JSON:
{
  "summary": "حداکثر ۲ جمله جمع‌بندی فارسی دربارهٔ این استاد بر اساس نظرات",
  "grading": "دست باز|معمولی|سختگیر|اطلاعات کافی نیست",
  "attendance": "حساس|معمولی|آسان|اطلاعات کافی نیست",
  "teaching": "توضیح کوتاه یا اطلاعات کافی نیست",
  "exam": "توضیح کوتاه یا اطلاعات کافی نیست",
  "sentiment": "مثبت|منفی|ترکیبی|داده کم",
  "positive": <عدد صحیح>,
  "negative": <عدد صحیح>,
  "evidence": ["حداکثر ۴ عبارت کوتاه (تا ۸۰ کاراکتر) مستند از نظرات"],
  "courses": ["فقط نام درس‌هایی که در متن نظرات واقعاً همراه این استاد آمده"],
  "terms": ["ترم‌هایی که در متن آمده"],
  "qa": [{"q": "پرسش محتمل دانشجو", "a": "جواب کوتاه مستند"}]
}
«qa» حداکثر ۲ آیتم و هر جواب حداکثر ۱ جمله باشد. جمع‌بندی و همهٔ رشته‌ها کوتاه باشند تا JSON کامل بماند.
"""


def load_names_from_txt(path: Path) -> list[str]:
    if not path.is_file():
        return []
    text = path.read_text(encoding="utf-8")
    return re.findall(r"^===\s*شناسنامه استاد:\s*(.+?)\s*===\s*$", text, re.MULTILINE)


def load_course_names(path: Path) -> list[str]:
    ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
    with zipfile.ZipFile(path) as z:
        if "xl/sharedStrings.xml" not in z.namelist():
            return []
        shared = [
            "".join(
                t.text or ""
                for t in si.iter("{http://schemas.openxmlformats.org/spreadsheetml/2006/main}t")
            )
            for si in ET.fromstring(z.read("xl/sharedStrings.xml")).findall("m:si", ns)  # noqa: S314
        ]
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
        return []
    col = next((i for i, h in enumerate(rows[0]) if "نام درس" in h), None)
    if col is None:
        return []
    return sorted({r[col].strip() for r in rows[1:] if len(r) > col and r[col].strip()})


def build_inputs(root: Path) -> dict[str, list[str]]:
    candidates_path = root / "professors_candidates.json"
    names = load_names_from_txt(root / "professors.txt")
    load_course_names(root / "courses.xlsx")
    if candidates_path.is_file():
        data = json.loads(candidates_path.read_text(encoding="utf-8"))
        inputs: dict[str, list[str]] = {}
        for name in names:
            items = data.get(name, [])
            lines = [f"- ({it.get('date', '')}) {it['text'][:420]}" for it in items[:32]]
            inputs[name] = lines
        for name, items in data.items():
            if name not in inputs and items:
                inputs[name] = [f"- ({it.get('date', '')}) {it['text'][:420]}" for it in items[:32]]
        return inputs
    # fallen back to professors.txt
    raw = (root / "professors.txt").read_text(encoding="utf-8")
    hits = list(re.finditer(r"^===\s*شناسنامه استاد:\s*(.+?)\s*===\s*$", raw, re.MULTILINE))
    inputs = {}
    for i, m in enumerate(hits):
        end = hits[i + 1].start() if i + 1 < len(hits) else len(raw)
        body = raw[m.end() : end]
        lines = []
        for line in body.splitlines():
            mm = re.match(r"^\s*\d+\.\s*(.*)$", line)
            if mm and len(mm.group(1).strip()) >= 15 and "🧑‍🏫" not in mm.group(1):
                lines.append("- " + mm.group(1).strip()[:420])
        inputs[m.group(1).strip()] = lines[:32]
    return inputs


def extract_json(text: str) -> dict | None:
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


def ask_model(name: str, lines: list[str], courses: list[str]) -> dict:
    context = "\n".join(lines)[:7000]
    course_hint = "، ".join(courses[:40])
    user = (
        f"استاد: {name}\n"
        f"نام درس‌های ارائه‌شده این ترم (فقط برای تشخیص نام درس، نه منبع نمره): {course_hint}\n\n"
        f"نظرات دانشجویان:\n{context}\n\n"
        "فقط JSON بخوان و فقط JSON برگردان."
    )
    payload = {
        "model": MODEL_NAME,
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": user},
        ],
        "stream": False,
        "think": False,
        "options": {
            "num_ctx": NUM_CTX,
            "num_predict": MAX_TOKENS,
            "temperature": 0.1,
            "top_p": 0.9,
        },
    }
    last_err = ""
    for _attempt in range(2):
        resp = requests.post(f"{OLLAMA_HOST}/api/chat", json=payload, timeout=TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        content = (data.get("message") or {}).get("content", "")
        obj = extract_json(content)
        if obj and isinstance(obj.get("summary"), str):
            return obj
        # اگر پاسخ به سقف توکن خورده ولی خلاصه ساخته شده، همان را نجات دهیم
        m = re.search(r'"summary"\s*:\s*"([^"]+)"', content)
        if m and len(m.group(1)) > 20:
            return {
                "summary": m.group(1),
                "grading": "اطلاعات کافی نیست",
                "attendance": "اطلاعات کافی نیست",
                "teaching": "اطلاعات کافی نیست",
                "exam": "اطلاعات کافی نیست",
                "sentiment": "داده کم",
                "positive": 0,
                "negative": 0,
                "evidence": [],
                "courses": [],
                "terms": [],
                "qa": [],
                "truncated": True,
            }
        last_err = content[:200]
    raise RuntimeError(f"JSON نامعتبر برای {name}: {last_err}")


def main() -> None:
    root = Path(__file__).resolve().parent
    inputs = build_inputs(root)
    courses = load_course_names(root / "courses.xlsx")
    profiles: dict[str, dict] = {}
    failed = []
    started = time.time()
    for index, (name, lines) in enumerate(inputs.items(), 1):
        if not lines:
            profiles[name] = {"summary": "نظر قابل استناد ثبت نشده است.", "sentiment": "داده کم"}
            continue
        try:
            obj = ask_model(name, lines, courses)
            for key in ("grading", "attendance", "teaching", "exam", "sentiment"):
                obj.setdefault(key, "اطلاعات کافی نیست")
            for key in ("positive", "negative"):
                obj[key] = int(obj.get(key) or 0)
            for key in ("evidence", "courses", "terms", "qa"):
                obj[key] = obj.get(key) if isinstance(obj.get(key), list) else []
            profiles[name] = obj
            print(f"[{index}/{len(inputs)}] ✅ {name} — {obj['summary'][:80]}")
        except Exception as exc:
            failed.append(name)
            print(f"[{index}/{len(inputs)}] ⚠️ {name}: {exc}", file=sys.stderr)
    out = {
        "version": 1,
        "model": MODEL_NAME,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "profiles": profiles,
    }
    (root / "distilled_professors.json").write_text(
        json.dumps(out, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    print(
        f"✅ تقطیر تمام شد: {len(profiles)} استاد، {len(failed)} خطا، "
        f"{round(time.time() - started)} ثانیه → distilled_professors.json"
    )


if __name__ == "__main__":
    main()
