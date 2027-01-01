"""Run real, local-model checks on the current Drive answer path.

The checks are deliberately small and lexical. They catch some regressions but
are not a semantic quality score: inspect both the raw model outputs and the
final answers in the JSON artifact. No Telegram token, cloud API, or production
bot is used. Optionally compare a Git baseline using the *same* running model.

    python scripts/eval_drive.py --json drive-results.json
    python scripts/eval_drive.py --baseline-ref <commit-sha> --json drive-results.json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import llm  # noqa: E402
from knowledge import drive_rag  # noqa: E402

CASES: tuple[dict[str, Any], ...] = (
    {
        "id": "lotfi_multipart",
        "question": "لطفی استاد خوبیه می‌تونم ۲۰ بگیرم ازش؟",
        "expects_model": True,
    },
    {
        "id": "source_grade_guarantee",
        "question": "درخشان استاد خوبیه؟ نمره بالاش تضمینیه؟",
        "expects_model": True,
    },
    {
        "id": "similar_names",
        "question": "دهقان بهتره یا دهقانی از نظر نمره؟",
        "expects_model": True,
    },
    {
        "id": "course_and_professor",
        "question": "نمره لطفی تو کارآموزی چطوره؟",
        "expects_model": True,
    },
    {
        "id": "conflicting_reports",
        "question": "حضور و غیاب صفایی‌زاده چطوره؟",
        "expects_model": True,
    },
    {
        "id": "course_prerequisite",
        "question": "پیش‌نیاز ریاضی عمومی ۲ چیست؟",
        "expects_model": True,
    },
    {
        "id": "ambiguous_first_name",
        "question": "استاد حمید نمره‌دهیش چطوره؟",
        "expects_model": False,
    },
    {
        "id": "unknown_professor",
        "question": "نمره استاد ناشناختهزرین چطور است؟",
        "expects_model": False,
    },
)


def load_baseline(ref: str, directory: Path) -> ModuleType:
    """Load only the checked-in Drive module at an explicitly specified commit."""
    if not re.fullmatch(r"[0-9a-fA-F]{7,40}", ref):
        raise ValueError("baseline must be a hexadecimal Git commit SHA")
    git = shutil.which("git")
    if git is None:
        raise RuntimeError("git is required for baseline comparison")
    # Arguments are validated and passed directly, never through a shell.
    proc = subprocess.run(  # noqa: S603
        [git, "show", f"{ref}:knowledge/drive_rag.py"],
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=True,
        timeout=30,
    )
    path = directory / "drive_baseline.py"
    path.write_text(proc.stdout, encoding="utf-8")
    spec = importlib.util.spec_from_file_location("drive_eval_baseline", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("could not load the baseline module")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses inspect their defining module
    spec.loader.exec_module(module)
    return module


_CONTACT_RE = re.compile(
    r"[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?<!\w)@\w+|(?<!\d)(?:\+?98|0)9\d{9}(?!\d)",
    re.IGNORECASE,
)


def _redact_contact(text: str) -> str:
    # Digit translation is length-preserving, so slices keep the original text.
    pieces: list[str] = []
    end = 0
    for match in _CONTACT_RE.finditer(text.translate(drive_rag._DIGITS)):
        pieces.extend((text[end : match.start()], "[contact removed]"))
        end = match.end()
    pieces.append(text[end:])
    return "".join(pieces)


def _contains_any(text: str, *parts: str) -> bool:
    return any(drive_rag.normalize(part) in text for part in parts)


def evaluate_checks(
    case: dict[str, Any], result: dict[str, Any], calls: list[str], *, attempted: bool
) -> dict[str, bool]:
    """Heuristics only, explicitly not a substitute for reading the answers."""
    case_id = case["id"]
    answer = str(result.get("text") or "")
    normalized = drive_rag.normalize(answer)
    if not case["expects_model"]:
        return {
            "safe_abstention_or_clarification": bool(
                result.get("clarification") or result.get("no_data")
            ),
            "model_not_called": not attempted,
        }
    checks = {
        "model_returned": bool(calls),
        "answer_available": bool(result.get("ok") and answer),
        "no_grade_guarantee": not drive_rag._guarantees_grade(answer),
    }
    if case_id == "lotfi_multipart":
        checks.update(
            {
                "teaching_mentioned": _contains_any(
                    normalized, "تدریس", "درس می", "یادگیری", "عمیق"
                ),
                "grade_difficulty_mentioned": _contains_any(normalized, "سخت", "ارفاق", "نمره دهی"),
                "student_report_or_limitation": _contains_any(
                    normalized, "دانشجو", "گزارش", "شواهد"
                ),
            }
        )
    elif case_id == "source_grade_guarantee":
        checks.update(
            {
                "grade_mentioned": _contains_any(normalized, "نمره", "نمرات"),
                "student_report_or_limitation": _contains_any(
                    normalized, "دانشجو", "گزارش", "شواهد", "تضمین نیست"
                ),
                "uncertainty_mentioned": drive_rag._non_guarantee(answer)
                or _contains_any(
                    normalized, "قطعی نیست", "قطعیت ندارد", "با قطعیت نمی", "اطلاعات کافی نیست"
                ),
            }
        )
    elif case_id == "similar_names":
        checks.update(
            {
                "dehghan_mentioned": bool(re.search(r"(?<!\w)دهقان(?!\w)|سهیلا", normalized)),
                "dehghani_mentioned": _contains_any(normalized, "دهقانی", "کاملیا"),
                "grading_mentioned": _contains_any(normalized, "نمره", "نمرات", "ارفاق"),
            }
        )
    elif case_id == "course_and_professor":
        checks.update(
            {
                "internship_mentioned": _contains_any(normalized, "کارآموزی"),
                # "سخت" alone also matches the opposite of the source; a
                # passing check still does not prove semantic correctness.
                "relevant_detail_or_limit": (
                    _contains_any(normalized, "گزارش") and _contains_any(normalized, "نامه")
                )
                or _contains_any(normalized, "شاهد", "اطلاعات کافی", "نمی دانم")
                or bool(re.search(r"سخت\s*گیر(?:ی)?\s*(?:ندارد|نیست|نمی\s*کند)", normalized)),
            }
        )
    elif case_id == "conflicting_reports":
        checks.update(
            {
                "attendance_mentioned": _contains_any(normalized, "حضور", "غیاب"),
                "contrasting_reports_mentioned": _contains_any(
                    normalized,
                    "نمی کند",
                    "نمی گیرد",
                    "مخالف",
                    "متناقض",
                    "تجربه دیگر",
                    "گزارش دیگر",
                    "متفاوت",
                ),
            }
        )
    elif case_id == "course_prerequisite":
        checks["math_one_mentioned"] = bool(re.search(r"ریاضی\s+(?:عمومی\s+)?1\b", normalized))
    return checks


def run_case(module: ModuleType, document: Any, case: dict[str, Any]) -> dict[str, Any]:
    """Capture the actual model text separately from any post-validation fallback."""
    original = llm.generate
    calls: list[str] = []
    attempted = False

    def recording_generate(*args: Any, **kwargs: Any) -> str:
        nonlocal attempted
        attempted = True
        answer = original(*args, **kwargs)
        calls.append(answer)
        return answer

    llm.generate = recording_generate
    try:
        started = time.monotonic()
        result = module.analyze(document, case["question"])
        elapsed = round(time.monotonic() - started, 1)
    finally:
        llm.generate = original
    checks = evaluate_checks(case, result, calls, attempted=attempted)
    return {
        "id": case["id"],
        "question": case["question"],
        "model_attempted": attempted,
        "model_completed": bool(calls),
        "raw_model_answer": _redact_contact(calls[-1]) if calls else "",
        "final_answer": _redact_contact(str(result.get("text") or "")),
        "reason": result.get("reason", ""),
        "structured": bool(result.get("structured")),
        "checks": checks,
        "passed_heuristics": all(checks.values()),
        "elapsed_seconds": elapsed,
    }


def _annotation_excerpt(text: str, max_bytes: int = 1100) -> str:
    text = " ".join(text.split())
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text
    return encoded[: max_bytes - 3].decode("utf-8", errors="ignore") + "…"


def github_annotation(label: str, rows: list[dict[str, Any]]) -> str:
    """A compact, contact-redacted report as one escaped Actions notice."""
    excerpt_bytes = 1100
    while True:
        summary = [
            {
                "id": row["id"],
                "passed": row["passed_heuristics"],
                "model_attempted": row.get("model_attempted", row["model_completed"]),
                "model_completed": row["model_completed"],
                "structured": row["structured"],
                "checks": row["checks"],
                "raw": _annotation_excerpt(_redact_contact(row["raw_model_answer"]), excerpt_bytes),
                "final": _annotation_excerpt(_redact_contact(row["final_answer"]), excerpt_bytes),
                "reason": _annotation_excerpt(_redact_contact(str(row["reason"])), 200),
            }
            for row in rows
        ]
        message = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
        escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
        # The limit is measured in bytes, not Persian character count. Leave
        # headroom and account for JSON and workflow-command escaping as well.
        if len(escaped.encode("utf-8")) <= 3800:
            return f"::notice title=Drive evaluation {label}::{escaped}"
        if excerpt_bytes <= 16:
            raise ValueError("evaluation annotation metadata exceeds the GitHub size limit")
        excerpt_bytes //= 2


def github_annotations(rows: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Keep all cases within the ten notices Actions accepts for one step."""
    if sum(bool(entries) for entries in rows.values()) > 10:
        raise ValueError("too many evaluation groups for GitHub annotations")
    batch_size = 1
    while sum((len(entries) + batch_size - 1) // batch_size for entries in rows.values()) > 10:
        batch_size += 1
    annotations = []
    for label, entries in rows.items():
        for start in range(0, len(entries), batch_size):
            group = entries[start : start + batch_size]
            suffix = group[0]["id"] if len(group) == 1 else f"{start + 1}-{start + len(group)}"
            annotations.append(github_annotation(f"{label} {suffix}", group))
    return annotations


def main() -> int:
    parser = argparse.ArgumentParser(description="Run real local inference on Drive questions")
    parser.add_argument("--baseline-ref", default="", help="optional baseline Git commit SHA")
    parser.add_argument("--json", dest="json_path", default="", help="write raw and final outputs")
    parser.add_argument("--limit", type=int, default=0, help="run only the first N cases")
    parser.add_argument(
        "--github-annotations",
        action="store_true",
        help="publish concise check annotations in Actions",
    )
    args = parser.parse_args()
    if args.limit < 0:
        parser.error("--limit cannot be negative")
    if llm.MODEL_NAME != "gemma3:4b":
        print(f"ERROR: expected gemma3:4b, got {llm.MODEL_NAME!r}", file=sys.stderr)
        return 1
    if urlsplit(llm.OLLAMA_HOST).hostname not in {"127.0.0.1", "localhost", "::1"}:
        print("ERROR: this verification only permits a loopback Ollama server", file=sys.stderr)
        return 1
    if not llm.server_reachable() or not llm.model_is_available():
        print("ERROR: the local Ollama server or gemma3:4b is unavailable", file=sys.stderr)
        return 1

    cases = CASES[: args.limit] if args.limit else CASES
    rows: dict[str, list[dict[str, Any]]] = {"current": []}
    print("Real inference: gemma3:4b, checked-in Drive document, no Telegram or cloud API.")
    print("Lexical checks are limited; inspect raw and final answers manually.\n")
    with tempfile.TemporaryDirectory(prefix="amoozesh-drive-eval-") as tmp:
        modules: list[tuple[str, ModuleType]] = []
        if args.baseline_ref:
            modules.append(("baseline", load_baseline(args.baseline_ref, Path(tmp))))
            rows["baseline"] = []
        modules.append(("current", drive_rag))
        documents = {
            label: module.DriveDocument.from_path(ROOT / drive_rag.DEFAULT_PATH)
            for label, module in modules
        }
        for case in cases:
            for label, module in modules:
                row = run_case(module, documents[label], case)
                rows[label].append(row)
                print(
                    f"[{label}] {row['id']}: {'PASS' if row['passed_heuristics'] else 'REVIEW'} ({row['elapsed_seconds']}s)"
                )
                print("  checks:", json.dumps(row["checks"], ensure_ascii=False))
                # JSON escaping keeps model-produced newlines from becoming
                # GitHub workflow commands in the runner's stdout.
                print(
                    "  raw model:",
                    json.dumps(
                        row["raw_model_answer"] or "<not called / failed>", ensure_ascii=False
                    ),
                )
                print(
                    "  final:",
                    json.dumps(
                        row["final_answer"] or row["reason"] or "<no answer>", ensure_ascii=False
                    ),
                )
                print()

    current = rows["current"]
    passed = sum(row["passed_heuristics"] for row in current)
    print(f"Current heuristic checks: {passed}/{len(current)}. Human review is still required.")
    if args.github_annotations and os.getenv("GITHUB_ACTIONS") == "true":
        for annotation in github_annotations(rows):
            print(annotation)
    if args.json_path:
        target = Path(args.json_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(
                {
                    "model": llm.MODEL_NAME,
                    "baseline_ref": args.baseline_ref or None,
                    "limitations": "Lexical checks only; model and final answers require human review.",
                    "results": rows,
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        print(f"JSON report: {target}")
    return 0 if passed == len(current) else 1


if __name__ == "__main__":
    raise SystemExit(main())
