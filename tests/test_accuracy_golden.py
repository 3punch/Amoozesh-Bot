"""تست‌های دقت: مجموعه‌ی طلایی ساختگی + رگرسیون هر اصلاح فاز ۲ (بدون مدل واقعی).

همان موارد eval/accuracy_golden.json در CI اجرا می‌شوند تا تضمین‌های خط لوله
(ربط شاهد، خودداری، حقیقت رسمی، روشن‌سازی، افشای تعارض، provenance) رگرسیون نخورند.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import deep  # noqa: E402
import distilled  # noqa: E402
import fallback  # noqa: E402
import prompts  # noqa: E402
from knowledge import rag  # noqa: E402
from scripts.eval_accuracy import (  # noqa: E402
    GOLDEN,
    ExtractiveStub,
    build_synthetic_store,
    resolve_query,
    score_case,
)

GOLDEN_DATA = json.loads(GOLDEN.read_text(encoding="utf-8"))
DIMENSIONS = ("factual_correctness", "evidence_relevance", "unsupported_claims", "abstention")


@pytest.fixture()
def synth_store(tmp_path):
    saved = (rag.DEFAULT_PATH, dict(rag._CACHE), distilled.PATH, distilled.CACHE)
    store = build_synthetic_store(GOLDEN_DATA["synthetic"], tmp_path)
    yield store
    rag.DEFAULT_PATH, rag._CACHE, distilled.PATH, distilled.CACHE = saved


@pytest.mark.parametrize("case_id", [c["id"] for c in GOLDEN_DATA["items"]])
def test_golden_case(case_id, synth_store, monkeypatch):
    case = next(c for c in GOLDEN_DATA["items"] if c["id"] == case_id)
    stub = ExtractiveStub()
    stub.subject = case.get("subject", "")
    stub.override = case.get("stub_reply")
    monkeypatch.setattr(deep, "_generate", stub)
    query = resolve_query(case, synth_store)
    result = deep.analyze(synth_store, query, provider="local")
    context, _meta = deep.build_deep_context(synth_store, query)
    scores = score_case(case, result, context)
    for dim in DIMENSIONS:
        assert scores[dim], (
            f"{case_id} failed {dim}: route={scores['route']} reason={result.get('reason')}"
        )


# ---------------------------------------------------------------- رگرسیون اصلاح‌ها


def test_aspect_keywords_do_not_over_trigger():
    # «یه سوال دارم» پرسش درباره‌ی ربات است نه امتحان؛ «برخورد» نباید نمره شود؛
    # «امروز» نباید زمان‌بندی شود.
    assert "exam" not in rag.wanted_aspects("یه سوال دارم، غلامیان چطوره؟")
    assert "grading" not in rag.wanted_aspects("برخوردش با دانشجو چطوره؟")
    assert "schedule" not in rag.wanted_aspects("امروز هوا خوبه")
    assert "grading" in rag.wanted_aspects("نمره دهیش چطوره؟")
    assert "attendance" in rag.wanted_aspects("حضور غیاب داره؟")


def test_no_fallback_to_unrelated_verified_claims(tmp_path):
    index = {
        "profiles": {
            "الف نمونه": {
                "verified": [
                    {
                        "claim_id": "a",
                        "aspect": "attendance",
                        "claim": "حضور غیاب الف نمونه جدی بود",
                        "polarity": "neutral",
                        "evidence": "direct",
                        "confidence": 0.9,
                        "status": "verified",
                        "source": {"message_id": 1, "date": "2026-10-01"},
                    },
                ],
                "conflicting": [],
                "outdated": [],
                "unverified": [],
                "conflicts": [],
            }
        }
    }
    path = tmp_path / "idx.json"
    path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    text, stats = rag.build_claim_context("امتحان الف نمونه چطوره؟", ["الف نمونه"], path=path)
    assert "حضور غیاب الف نمونه جدی بود" not in text  # شاهد بی‌ربط سرو نمی‌شود
    assert "شاهد مستندی ثبت نشده" in text
    assert stats["relevant"] == 0


def test_stale_time_sensitive_claim_labelled(tmp_path):
    index = {
        "profiles": {
            "ب نمونه": {
                "verified": [
                    {
                        "claim_id": "old",
                        "aspect": "exam",
                        "claim": "امتحان ب نمونه سخت بود",
                        "polarity": "negative",
                        "evidence": "direct",
                        "confidence": 0.9,
                        "status": "verified",
                        "source": {"message_id": 2, "date": "2024-01-01"},
                    },
                ],
                "conflicting": [],
                "outdated": [],
                "unverified": [],
                "conflicts": [],
            }
        }
    }
    path = tmp_path / "idx.json"
    path.write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    assert rag.is_stale(index["profiles"]["ب نمونه"]["verified"][0])
    _text, stats = rag.build_claim_context("امتحان ب نمونه چطوره؟", ["ب نمونه"], path=path)
    assert stats["relevant"] == 0  # ادعای کهنه شاهد جاری نیست


def test_cross_attribution_guard():
    known = {"آرش نمونه‌پور", "بهار آزمایشی"}
    text = "نمره بهار آزمایشی از آرش نمونه‌پور بهتر بود"
    assert rag.mentions_other_professor(text, "آرش نمونه‌پور", known, {"آرش نمونه‌پور"})
    assert not rag.mentions_other_professor(
        text, "آرش نمونه‌پور", known, {"آرش نمونه‌پور", "بهار آزمایشی"}
    )


def test_questionish_claim_detected():
    assert rag.is_questionish("امتحان نیما پرسشی چطور")
    assert not rag.is_questionish("امتحان بهار آزمایشی از جزوه بود")


def test_verifier_accepts_honest_abstention():
    ok, why = deep.verify_analysis_text(prompts.ABSTENTION_LINE, "x" * 5000)
    assert ok, why
    ok, why = deep.verify_analysis_text("اطلاعات موجود نیست.", "y" * 5000)
    assert ok, why  # جمله‌ی کوتاه خودداری دیگر رد نمی‌شود


def test_verifier_still_rejects_fabrication():
    ctx = "کلاس شنبه از 10:00 تا 12:00 است."
    ok, why = deep.verify_analysis_text("نتیجه: کلاس او شنبه ۲۱:۴۵ است و سخت.", ctx)
    assert not ok and "ساعت ساختگی" in why


def test_followup_reference_ttl_and_anaphora(synth_store):
    name = "آرش نمونه‌پور"
    now = time.time()
    assert deep.followup_reference(synth_store, "حضور غیابش چطوره؟", name, now) == name
    # نام صریح در پرسش ⇒ نیازی به مرجع حافظه نیست
    assert deep.followup_reference(synth_store, "نمره بهار آزمایشی چطوره؟", name, now) is None
    # بدون اشاره‌ی ضمیر ⇒ وصل نمی‌شود
    assert deep.followup_reference(synth_store, "سلام ممنون", name, now) is None
    # مرجع کهنه ⇒ وصل نمی‌شود
    assert deep.followup_reference(synth_store, "غیابش چطوره؟", name, now - 9999, now=now) is None


def test_official_facts_units_and_ambiguity(synth_store):
    text, kind = fallback.official_facts_answer(synth_store, "درس آزمایشی الف چند واحده؟")
    assert kind == "structured" and "۳ واحد نظری" in text and "۱ واحد عملی" in text
    text, kind = fallback.official_facts_answer(synth_store, "کارگاه نمونه چند واحده؟")
    assert kind == "clarification" and "کارگاه نمونه ۱" in text and "کارگاه نمونه ۲" in text
    assert fallback.official_facts_answer(synth_store, "نمره دهی آرش نمونه‌پور چطوره؟") is None


def test_course_row_includes_units(synth_store):
    row = synth_store.courses.iloc[0]
    formatted = synth_store.format_course_row(row)
    assert "واحد:" in formatted and "نظری" in formatted


def test_compose_answer_no_fake_model_header():
    import EntekhabVahedBot as bot

    for flag in ("clarification", "abstained", "structured"):
        result = {"ok": True, "text": "متن نمونه", flag: True, "model_called": False}
        out = bot.compose_answer(result)
        assert out == "متن نمونه"
        assert "تحلیل مدل محلی" not in out
    model_result = {"ok": True, "text": "نتیجه: تست", "model": "gemma3:4b"}
    assert "تحلیل مدل محلی" in bot.compose_answer(model_result)


def test_api_quota_refunded_when_no_model_call(monkeypatch):
    import EntekhabVahedBot as bot

    refunded = []
    monkeypatch.setattr(bot.QUOTA, "refund", lambda uid, kind: refunded.append((uid, kind)))
    result = {"ok": True, "text": "❓ کدام استاد؟", "clarification": True, "model_called": False}
    out = bot.compose_api_text(result, user_id=42)
    assert out == "❓ کدام استاد؟"
    assert refunded == [(42, "api")]


def test_bot_resolve_question_uses_chat_memory(synth_store, monkeypatch):
    import EntekhabVahedBot as bot

    monkeypatch.setattr(bot, "STORE", synth_store)
    ctx = SimpleNamespace(chat_data={}, user_data={})
    # پرسش اول نام استاد را در حافظه می‌گذارد
    bot._resolve_question("نمره دهی آرش نمونه‌پور چطوره؟", ctx)
    assert ctx.chat_data["last_professor"]["name"] == "آرش نمونه‌پور"
    # پرسش پیگیریِ ضمیردار به همان استاد وصل می‌شود
    resolved = bot._resolve_question("حضور غیابش چطوره؟", ctx)
    assert "آرش نمونه‌پور" in resolved
