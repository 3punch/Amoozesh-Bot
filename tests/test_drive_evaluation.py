"""The local-model evaluation must distinguish raw output from post-validation."""

from __future__ import annotations

import json

import llm
import pytest
from knowledge import drive_rag
from scripts import eval_drive


def test_eval_records_actual_model_text_and_structured_replacement(monkeypatch) -> None:
    document = drive_rag.DriveDocument(
        "بخش ج) تجربه‌های دانشجویان\n\n"
        "--- استاد: فرهاد حسین‌زاده لطفی ---\n"
        "تدریس: دقیق و عمیق گزارش شده است.\n"
        "امتحان و نمره: نمره‌دهی سخت‌گیرانه گزارش شده است.\n"
    )
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "این مورد در اطلاعات موجود نیست.")
    row = eval_drive.run_case(drive_rag, document, eval_drive.CASES[0])
    assert row["model_attempted"] and row["model_completed"]
    assert row["raw_model_answer"] == "این مورد در اطلاعات موجود نیست."
    assert row["structured"] and "سخت‌گیرانه" in row["final_answer"]
    assert row["passed_heuristics"]


def test_eval_does_not_count_failed_inference_as_a_real_response(monkeypatch) -> None:
    document = drive_rag.DriveDocument(
        "بخش ج) تجربه‌ها\n--- استاد: فرهاد حسین‌زاده لطفی ---\nتدریس: خوب است."
    )

    def fail(*_args, **_kwargs):
        raise llm.LLMError("model unavailable")

    monkeypatch.setattr(llm, "generate", fail)
    row = eval_drive.run_case(drive_rag, document, eval_drive.CASES[0])
    assert row["model_attempted"] and not row["model_completed"]
    assert not row["passed_heuristics"]
    assert not row["raw_model_answer"]


def test_eval_rejects_unvalidated_baseline_refs(tmp_path) -> None:
    with pytest.raises(ValueError, match="commit SHA"):
        eval_drive.load_baseline("main; echo bad", tmp_path)


def test_eval_checks_actual_model_and_loopback_before_running(monkeypatch, capsys) -> None:
    monkeypatch.setattr(eval_drive.sys, "argv", ["eval_drive.py"])
    monkeypatch.setattr(llm, "MODEL_NAME", "not-the-model")
    assert eval_drive.main() == 1
    assert "expected gemma3:4b" in capsys.readouterr().err
    monkeypatch.setattr(llm, "MODEL_NAME", "gemma3:4b")
    monkeypatch.setattr(llm, "OLLAMA_HOST", "https://remote.example.test")
    assert eval_drive.main() == 1
    assert "loopback" in capsys.readouterr().err


def test_heuristic_flags_an_unsupported_grade_guarantee() -> None:
    result = {"ok": True, "text": "لطفی تدریس خوبی دارد و حتماً نمره ۲۰ می‌گیری."}
    checks = eval_drive.evaluate_checks(eval_drive.CASES[0], result, ["raw response"])
    assert checks["model_returned"] and not checks["no_grade_guarantee"]


def test_report_redacts_contact_and_escapes_actions_commands(monkeypatch) -> None:
    raw = "نمره ۲۰ است\n::warning::unsafe\nstudent@example.com ۰۹۱۲۳۴۵۶۷۸۹"
    assert eval_drive._redact_contact(raw) == (
        "نمره ۲۰ است\n::warning::unsafe\n[contact removed] [contact removed]"
    )
    document = drive_rag.DriveDocument(
        "بخش ج) تجربه‌ها\n--- استاد: فرهاد حسین‌زاده لطفی ---\n"
        "تدریس: دقیق است.\nامتحان و نمره: سخت‌گیر است."
    )
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: raw)
    row = eval_drive.run_case(drive_rag, document, eval_drive.CASES[0])
    annotation = eval_drive.github_annotation("current", [row])
    assert annotation.startswith("::notice title=Drive evaluation current::")
    assert "\n" not in annotation and "student@example.com" not in annotation
    assert "[contact removed]" in annotation


def test_individual_annotation_keeps_persian_output_within_github_byte_limit() -> None:
    row = {
        "id": "long_case",
        "passed_heuristics": True,
        "model_completed": True,
        "structured": True,
        "checks": {"ok": True},
        "raw_model_answer": "متن طولانی " * 500,
        "final_answer": "پاسخ طولانی " * 500,
        "reason": "ok",
    }
    annotation = eval_drive.github_annotation("current long_case", [row])
    payload = annotation.split("::", 2)[2]
    assert len(payload.encode("utf-8")) < 4096
    assert json.loads(payload)[0]["final"].endswith("…")
