"""Regression tests for helpful answers grounded only in the checked-in knowledge."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import EntekhabVahedBot as bot
import llm
import pytest
from knowledge import drive_rag

ROOT = Path(__file__).resolve().parents[1]

DOCUMENT = """بخش ب) ارائه‌ها

درس: درس آزمایشی | واحد: ۳ نظری + ۰ عملی | پیش‌نیاز: درس پایه
- ارائه ۱۲۳ | استاد: نیلوفر رستگار | ساعت کلاس: ۱۰:۲۰ | ظرفیت: ۲۰
- ارائه ۱۲۴ | استاد: آرش احمدی | ساعت کلاس: ۱۲:۲۰ | ظرفیت: ۲۰

بخش ج) تجربه‌های دانشجویان

--- استاد: نیلوفر رستگار (شواهد: متوسط) ---
تدریس: دانشجویان می‌گویند تدریسش دقیق و قابل فهم است.
امتحان و نمره: چند دانشجو نمره‌دهی را سخت‌گیرانه گزارش کرده‌اند.
حضور: حضور در ۲۰ جلسه گزارش شده است.

--- استاد: آرش احمدی (شواهد: کم) ---
تدریس: بعضی دانشجویان کلاس را قابل فهم دانسته‌اند.
امتحان و نمره: یک دانشجو نمره ۲۰ گرفته است.

--- استاد: بهار احمدی (شواهد: کم) ---
تدریس: توضیحات مختصر گزارش شده است.
امتحان و نمره: اطلاعات کافی در گزارش‌ها نیست.

بخش ج-۲) جزئیات بیشتر استادها به تفکیک درس
- رستگار — درس آزمایشی: تمرین منظم دارد و امتحانش سخت گزارش شده است.
- آرش احمدی — درس آزمایشی: یک دانشجو از نمره خوب گفته است.
"""


@pytest.fixture
def document() -> drive_rag.DriveDocument:
    return drive_rag.DriveDocument(DOCUMENT)


def test_real_lotfi_question_prioritizes_relevant_professor_evidence() -> None:
    document = drive_rag.DriveDocument.from_path(ROOT / "knowledge/drive_knowledge.txt")
    context, meta = document.context("لطفی استاد خوبیه و می‌تونم ۲۰ بگیرم؟")
    assert meta["professors"] == ["فرهاد حسین‌زاده لطفی"]
    assert "تدریس: بسیار دقیق" in context
    assert "امتحان و نمره: بسیار سخت‌گیر" in context
    assert "ساعت کلاس:" not in context
    assert "استاد: محمد ایزدیخواه" not in context
    assert meta["chars"] <= drive_rag.CONTEXT_CHARS


def test_subject_evidence_is_not_mixed_with_another_professor(document) -> None:
    context, meta = document.context("رستگار استاد خوبیه؟ میتونم ۲۰ بگیرم؟")
    assert meta["professors"] == ["نیلوفر رستگار"]
    assert "تدریسش دقیق و قابل فهم" in context
    assert "نمره‌دهی را سخت‌گیرانه" in context
    assert "آرش احمدی" not in context
    assert "ساعت کلاس:" not in context


def test_ambiguous_surname_asks_instead_of_guessing(document, monkeypatch) -> None:
    def forbidden(*_args, **_kwargs):
        pytest.fail("the model should not be called for an ambiguous name")

    monkeypatch.setattr(llm, "generate", forbidden)
    result = drive_rag.analyze(document, "استاد احمدی نمره‌دهیش چطوره؟")
    assert result["ok"] and result["clarification"]
    assert "آرش احمدی" in result["text"] and "بهار احمدی" in result["text"]
    assert result["model_called"] is False


def test_unknown_professor_and_unresolved_followup_do_not_guess(document, monkeypatch) -> None:
    def forbidden(*_args, **_kwargs):
        pytest.fail("the model should not be called without an identified professor")

    monkeypatch.setattr(llm, "generate", forbidden)
    unknown = drive_rag.analyze(document, "استاد ناشناختهزرین ۲۰ می‌دهد؟")
    assert unknown.get("no_data") or unknown.get("clarification")
    followup = drive_rag.analyze(document, "نمره‌دهیش چطوره؟")
    assert followup["clarification"]
    assert followup["model_called"] is False


def test_comparison_includes_only_named_professors(document) -> None:
    context, meta = document.context("رستگار یا آرش احمدی برای نمره بهترند؟")
    assert set(meta["professors"]) == {"نیلوفر رستگار", "آرش احمدی"}
    assert "بهار احمدی" not in context
    assert "ساعت کلاس:" not in context


def test_schedule_records_keep_course_heading(document) -> None:
    context, meta = document.context("کلاس رستگار چه ساعتی است؟")
    assert meta["professors"] == ["نیلوفر رستگار"]
    assert "درس: درس آزمایشی" in context
    assert "۱۰:۲۰" in context
    assert "آرش احمدی" not in context


def test_numeric_support_does_not_turn_times_or_session_counts_into_grades() -> None:
    evidence = "ساعت ۱۰:۲۰ است. حضور در ۲۰ جلسه و نمره ۱۸ گزارش شد."
    assert drive_rag.numbers_are_supported("ساعت ۱۰:۲۰ است.", evidence)
    assert drive_rag.numbers_are_supported("در ۲۰ جلسه حاضر بود.", evidence)
    assert drive_rag.numbers_are_supported("نمره ۱۸ گزارش شده است.", evidence)
    assert not drive_rag.numbers_are_supported("حتماً نمره ۲۰ می‌گیری.", evidence)
    assert not drive_rag.numbers_are_supported("۲۰ می‌گیری.", "ساعت امتحان ۱۰:۲۰ است.")
    assert not drive_rag.numbers_are_supported("ساعت ۱۰:۱۸ است.", evidence)


def test_blanket_abstention_yields_partial_attributed_evidence(document, monkeypatch) -> None:
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "این مورد در اطلاعات موجود نیست.")
    result = drive_rag.analyze(document, "رستگار استاد خوبیه و میتونم ۲۰ بگیرم؟")
    assert result["ok"] and result["structured"]
    assert result["model_called"] is True
    assert "گزارش" in result["text"]
    assert "تدریس" in result["text"] and "نمره" in result["text"]
    assert "سخت‌گیرانه" in result["text"]
    assert "تضمین" in result["text"]
    assert "تحلیل مدل" not in bot.compose_answer(result)


def test_invented_grade_is_rejected_and_does_not_leak_into_fallback(document, monkeypatch) -> None:
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "با رستگار حتماً نمره ۲۰ می‌گیری.")
    result = drive_rag.analyze(document, "رستگار استاد خوبیه و میتونم ۲۰ بگیرم؟")
    assert result["ok"] and result["structured"]
    assert "حتماً" not in result["text"]
    assert "سخت‌گیرانه" in result["text"]
    assert "تضمین" in result["text"]


def test_model_partial_answer_is_kept_and_context_remains_user_data(document, monkeypatch) -> None:
    captured = []

    def generate(messages, **_kwargs):
        captured.extend(messages)
        return "طبق گزارش‌ها تدریسش دقیق است و نمره‌دهی سخت‌گیرانه است؛ نمره خاصی تضمین نیست."

    monkeypatch.setattr(llm, "generate", generate)
    result = drive_rag.analyze(document, "رستگار استاد خوبیه و نمره‌دهیش چطوره؟")
    assert result["ok"] and not result.get("structured")
    assert result["model_called"] is True
    assert [m["role"] for m in captured] == ["system", "user"]
    assert "تدریسش دقیق و قابل فهم" not in captured[0]["content"]
    assert "تدریسش دقیق و قابل فهم" in captured[1]["content"]
    assert "آرش احمدی" not in captured[1]["content"]


def test_fallback_does_not_invent_unrelated_aspect(document, monkeypatch) -> None:
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "این مورد در اطلاعات موجود نیست.")
    result = drive_rag.analyze(document, "درباره پژوهش‌های رستگار چه اطلاعاتی داری؟")
    assert result["ok"] and not result.get("structured")
    assert "این مورد در اطلاعات موجود نیست" in result["text"]


def test_drive_followup_memory_is_scoped_by_chat_and_user(document, monkeypatch) -> None:
    monkeypatch.setattr(bot, "DRIVE_DOCUMENT", document)
    context = SimpleNamespace(user_data={})
    original = "استاد رستگار خوبه؟"
    assert bot._resolve_drive_question(original, context, chat_id=7, user_id=12) == original
    resolved = bot._resolve_drive_question("نمره‌دهیش چطوره؟", context, chat_id=7, user_id=12)
    assert "نیلوفر رستگار" in resolved
    assert (
        bot._resolve_drive_question("نمره‌دهیش چطوره؟", context, chat_id=8, user_id=12)
        == "نمره‌دهیش چطوره؟"
    )
    assert (
        bot._resolve_drive_question("نمره‌دهیش چطوره؟", context, chat_id=7, user_id=13)
        == "نمره‌دهیش چطوره؟"
    )


def test_drive_followup_expires_and_comparison_clears_reference(document, monkeypatch) -> None:
    monkeypatch.setattr(bot, "DRIVE_DOCUMENT", document)
    context = SimpleNamespace(user_data={})
    bot._resolve_drive_question("استاد رستگار خوبه؟", context, chat_id=7, user_id=12)
    context.user_data["drive_last_professor"]["ts"] -= 601
    assert (
        bot._resolve_drive_question("امتحانش چطوره؟", context, chat_id=7, user_id=12)
        == "امتحانش چطوره؟"
    )
    bot._resolve_drive_question("رستگار یا آرش احمدی؟", context, chat_id=7, user_id=12)
    assert (
        bot._resolve_drive_question("امتحانش چطوره؟", context, chat_id=7, user_id=12)
        == "امتحانش چطوره؟"
    )


def test_numbered_course_does_not_match_its_prerequisite_or_other_offering() -> None:
    document = drive_rag.DriveDocument.from_path(ROOT / "knowledge/drive_knowledge.txt")
    missing, _ = document.context("ریاضی عمومی ۱ با سمائی چه ساعتی است؟")
    assert missing == ""
    context, _ = document.context("ساعت ریاضی عمومی ۲ با سمائی چنده؟")
    assert "درس: ریاضی عمومی 2" in context
    assert "درس: معادلات دیفرانسیل" not in context


def test_course_name_with_a_professor_surname_does_not_select_professor() -> None:
    document = drive_rag.DriveDocument.from_path(ROOT / "knowledge/drive_knowledge.txt")
    context, meta = document.context("تاریخ تحلیلی صدر اسلام چیه؟")
    assert meta["professors"] == []
    assert "استاد: احسان صدر" not in context
    assert "تاریخ امامت" in context


def test_unrecognized_person_plus_known_course_does_not_select_someone_else(monkeypatch) -> None:
    document = drive_rag.DriveDocument.from_path(ROOT / "knowledge/drive_knowledge.txt")
    monkeypatch.setattr(
        llm, "generate", lambda *_a, **_k: pytest.fail("wrong person reached model")
    )
    result = drive_rag.analyze(document, "تدریس ناشناختهزرین برای ریاضی ۲ چطور است؟")
    assert result["no_data"] and not result["model_called"]


def test_formal_rules_keep_parent_heading_and_relevant_conditions() -> None:
    document = drive_rag.DriveDocument.from_path(ROOT / "knowledge/drive_knowledge.txt")
    context, meta = document.context("معرفی به استاد چند واحد میشه؟")
    assert not meta["unknown_professor"]
    assert "حداکثر ۸ واحد نظری" in context
    assert "استاد: مهدی آژینی" not in context


def test_course_specific_grade_does_not_import_general_or_other_course_grade(monkeypatch) -> None:
    document = drive_rag.DriveDocument.from_path(ROOT / "knowledge/drive_knowledge.txt")
    context, _ = document.context("نمره لطفی تو کارآموزی چطوره؟")
    assert "کارآموزی با لطفی: سخت‌گیری ندارد" in context
    assert "نمره‌دهی خیلی سخت‌گیرانه" not in context
    assert "مبانی علوم ریاضی:" not in context
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "نمره‌دهی کارآموزی راحت است.")
    result = drive_rag.analyze(document, "نمره لطفی تو کارآموزی چطوره؟")
    assert result["structured"] and "گزارش و نامه کارآموزی" in result["text"]
    assert "نمره‌دهیِ همین درس شاهد مشخصی" in result["text"]
    assert "نمره‌دهی کارآموزی راحت است" not in result["text"]


def test_incomplete_comparison_and_other_professor_claim_are_replaced(
    document, monkeypatch
) -> None:
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "رستگار سخت‌گیرانه نمره می‌دهد.")
    result = drive_rag.analyze(document, "رستگار یا آرش احمدی برای نمره بهترند؟")
    assert result["structured"]
    assert "نیلوفر رستگار" in result["text"] and "آرش احمدی" in result["text"]
    assert "بهار احمدی" not in result["text"]

    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "آرش احمدی به رستگار نمره ۲۰ می‌دهد.")
    result = drive_rag.analyze(document, "نمره‌دهی رستگار چطوره؟")
    assert result["structured"] and "آرش احمدی" not in result["text"]


def test_grade_guarantees_are_rejected_even_when_twenty_is_a_real_grade() -> None:
    evidence = "یک دانشجو گفته نمره ۲۰ گرفته است."
    assert drive_rag.numbers_are_supported("یک دانشجو نمره ۲۰ گرفته است.", evidence)
    assert drive_rag._guarantees_grade("حتماً نمره ۲۰ می‌گیری")
    assert drive_rag._guarantees_grade("۲۰ رو بهت میده")
    assert not drive_rag._guarantees_grade("نمره ۲۰ تضمین نیست")
    assert drive_rag.numbers_are_supported("نمره ۲۰ تضمین نیست", "تدریس دقیق است.", "۲۰ می‌گیرم؟")
    assert not drive_rag.numbers_are_supported(
        "ظرفیت ۲۰ است و نمره تضمین نیست.", "ظرفیت ۲۵ است.", "۲۰ می‌گیرم؟"
    )


def test_fallback_does_not_repeat_private_or_instruction_like_text(monkeypatch) -> None:
    document = drive_rag.DriveDocument(
        "بخش ج) تجربه‌ها\n\n--- استاد: نیلوفر رستگار ---\n"
        "تدریس: برای جزئیات به student@example.com ایمیل بزن.\n"
        "امتحان و نمره: گزارش شده سخت‌گیر است."
    )
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "این مورد در اطلاعات موجود نیست.")
    result = drive_rag.analyze(document, "تدریس و نمره رستگار چطوره؟")
    assert "student@example.com" not in result.get("text", "")
    assert "سخت‌گیر" in result["text"]


def test_missing_model_is_not_disguised_as_model_analysis(document, monkeypatch) -> None:
    def unavailable(*_args, **_kwargs):
        raise llm.LLMError("offline")

    monkeypatch.setattr(llm, "generate", unavailable)
    result = drive_rag.analyze(document, "رستگار خوبه؟")
    assert not result["ok"] and result["model_failed"] and result["model_called"]
    assert not result.get("structured")


def test_memory_unknown_name_or_changed_course_clears_reference(document, monkeypatch) -> None:
    monkeypatch.setattr(bot, "DRIVE_DOCUMENT", document)
    context = SimpleNamespace(user_data={})
    bot._resolve_drive_question("استاد رستگار خوبه؟", context, chat_id=7, user_id=12)
    bot._resolve_drive_question("استاد ناشناختهزرین چطوره؟", context, chat_id=7, user_id=12)
    assert (
        bot._resolve_drive_question("امتحانش چطوره؟", context, chat_id=7, user_id=12)
        == "امتحانش چطوره؟"
    )
    bot._resolve_drive_question("استاد رستگار خوبه؟", context, chat_id=7, user_id=12)
    bot._resolve_drive_question("پیش‌نیاز درس آزمایشی چیه؟", context, chat_id=7, user_id=12)
    assert (
        bot._resolve_drive_question("امتحانش چطوره؟", context, chat_id=7, user_id=12)
        == "امتحانش چطوره؟"
    )


def test_conflicting_attendance_reports_are_not_silently_one_sided(monkeypatch) -> None:
    document = drive_rag.DriveDocument.from_path(ROOT / "knowledge/drive_knowledge.txt")
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "حضور برای صفایی‌زاده مهم است.")
    result = drive_rag.analyze(document, "حضور و غیاب صفایی‌زاده چطوره؟")
    assert result["structured"]
    assert "حضور و غیاب نمی‌کند" in result["text"]
    assert "حضور حساس" in result["text"]
    assert "تجربه دیگر" in result["text"]


def test_generic_professor_question_requests_a_subject(document, monkeypatch) -> None:
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: pytest.fail("unnamed professor"))
    result = drive_rag.analyze(document, "بهترین استاد کیه؟")
    assert result["clarification"] and not result["model_called"]


def test_telegram_text_and_deep_command_share_drive_followup(document, monkeypatch) -> None:
    import asyncio

    monkeypatch.setattr(bot, "KNOWLEDGE_SOURCE", "drive")
    monkeypatch.setattr(bot, "DRIVE_DOCUMENT", document)
    questions = []

    async def analyze(_store, query):
        questions.append(query)
        return {"ok": True, "text": "پاسخ آزمایشی", "meta": {}}

    class Message:
        def __init__(self, text):
            self.text = text
            self.chat_id = 7
            self.from_user = SimpleNamespace(id=12)
            self.chat = SimpleNamespace(send_action=self.send_action)

        async def reply_text(self, _text, **_kwargs):
            return SimpleNamespace(delete=self.delete)

        async def delete(self):
            pass

        async def send_action(self, _action):
            pass

    monkeypatch.setattr(bot, "_analyze_local", analyze)
    context = SimpleNamespace(user_data={}, bot=SimpleNamespace(username="testbot"), args=[])
    asyncio.run(
        bot._handle_message_inner(SimpleNamespace(message=Message("استاد رستگار خوبه؟")), context)
    )
    asyncio.run(
        bot._handle_message_inner(SimpleNamespace(message=Message("نمره‌دهیش چطوره؟")), context)
    )
    asyncio.run(
        bot._analysis_command_inner(
            SimpleNamespace(message=Message("/deep امتحانش چطوره؟")),
            context,
            "deep",
            question_override="امتحانش چطوره؟",
        )
    )
    assert questions[0] == "استاد رستگار خوبه؟"
    assert "نیلوفر رستگار" in questions[1]
    assert "نیلوفر رستگار" in questions[2]


def test_only_missing_part_of_a_multipart_question_is_marked_unknown(monkeypatch) -> None:
    document = drive_rag.DriveDocument(
        "بخش ج) تجربه‌ها\n\n--- استاد: نیلوفر رستگار ---\nتدریس: توضیح روشن و دقیق گزارش شده است.\n"
    )
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "این مورد در اطلاعات موجود نیست.")
    result = drive_rag.analyze(document, "تدریس و پژوهش رستگار چطور است؟")
    assert result["structured"]
    assert "توضیح روشن و دقیق" in result["text"]
    assert "دربارهٔ پژوهش شاهد مشخصی" in result["text"]
    result = drive_rag.analyze(document, "رستگار استاد خوبیه و میتونم ۲۰ بگیرم؟")
    assert "توضیح روشن و دقیق" in result["text"]
    assert "دربارهٔ نمره‌دهی شاهد مشخصی" in result["text"]
    assert "تضمین" in result["text"]


def test_source_evidence_strength_is_reported_as_the_documents_label(document, monkeypatch) -> None:
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "این مورد در اطلاعات موجود نیست.")
    result = drive_rag.analyze(document, "رستگار خوبه؟")
    assert result["structured"]
    assert "برچسب کلی شواهد در دانش‌نامه: متوسط" in result["text"]


def test_first_name_with_teacher_context_is_unique_or_explicitly_ambiguous(
    document, monkeypatch
) -> None:
    resolved = document.identify_professors("آرش نمره‌دهیش چطوره؟")
    assert resolved.names == ("آرش احمدی",) and not resolved.ambiguous
    snapshot = drive_rag.DriveDocument.from_path(ROOT / "knowledge/drive_knowledge.txt")
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: pytest.fail("ambiguous first name"))
    result = drive_rag.analyze(snapshot, "حمید نمره‌دهیش چطوره؟")
    assert (
        result["clarification"]
        and "حمید رزاقی" in result["text"]
        and "حمید رسولی" in result["text"]
    )


def test_numeric_guard_does_not_confuse_course_number_with_unit_count() -> None:
    evidence = "ریاضی عمومی ۲: ۳ واحد؛ پیش‌نیاز: ریاضی عمومی ۱."
    assert drive_rag.numbers_are_supported(
        "ریاضی عمومی ۲، ۳ واحد است و پیش‌نیاز آن ریاضی عمومی ۱ است.", evidence
    )
    assert drive_rag._guarantees_grade("نمره ۱۸ می‌گیری")


def test_unknown_comparison_partner_or_leading_name_is_not_silently_ignored(monkeypatch) -> None:
    document = drive_rag.DriveDocument.from_path(ROOT / "knowledge/drive_knowledge.txt")
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: pytest.fail("unidentified person"))
    for query in (
        "لطفی و ناشناختهزرین برای بهینه سازی خطی بهترن؟",
        "ناشناختهزرین برای ریاضی عمومی ۲ چطوره؟",
    ):
        result = drive_rag.analyze(document, query)
        assert result["no_data"] and not result["model_called"]


def test_model_output_with_contact_details_is_not_sent(document, monkeypatch) -> None:
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "تدریس خوب است؛ student@example.com")
    result = drive_rag.analyze(document, "تدریس رستگار چطوره؟")
    assert result["structured"] and "student@example.com" not in result["text"]


def test_model_cannot_invent_a_ranking_between_two_separate_student_reports(monkeypatch) -> None:
    document = drive_rag.DriveDocument.from_path(ROOT / "knowledge/drive_knowledge.txt")
    monkeypatch.setattr(
        llm,
        "generate",
        lambda *_a, **_k: (
            "کاملیا دهقانی از نظر نمره قطعاً بهتر از سهیلا دهقان است؛ هر دو نمره‌دهی خوبی دارند."
        ),
    )
    result = drive_rag.analyze(document, "دهقان بهتره یا دهقانی از نظر نمره؟")
    assert result["structured"]
    assert "سهیلا دهقان چناری" in result["text"]
    assert "کاملیا دهقانی کهنه‌شهری" in result["text"]
    assert "قطعاً بهتر" not in result["text"]
    assert "رتبه‌بندی قطعی نمی‌شود" in result["text"]


def test_evidence_fallback_does_not_repeat_source_grade_guarantees(monkeypatch) -> None:
    document = drive_rag.DriveDocument.from_path(ROOT / "knowledge/drive_knowledge.txt")
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "اطلاعات کافی نیست.")
    result = drive_rag.analyze(document, "درخشان استاد خوبیه و نمره ۲۰ میده؟")
    assert result["ok"] and result["structured"]
    assert "چند دانشجو گفته‌اند با درخشان نمره خوبی گرفته‌اند" in result["text"]
    assert "تقریباً تضمین‌شده" not in result["text"]
    assert not drive_rag._guarantees_grade(result["text"])
    assert "نمی‌شود گرفتن نمرهٔ مشخصی را تضمین کرد" in result["text"]


def test_grade_guarantee_in_a_following_clause_is_also_rejected(document, monkeypatch) -> None:
    answer = "نمره رستگار خوب است؛ تضمین شده است."
    assert drive_rag._guarantees_grade(answer)
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: answer)
    result = drive_rag.analyze(document, "نمره رستگار چطور است؟")
    assert result["structured"] and "تضمین شده است" not in result["text"]


def test_course_specific_guarantee_is_not_repeated_or_detached_from_its_course(monkeypatch) -> None:
    document = drive_rag.DriveDocument(
        DOCUMENT.replace(
            "رستگار — درس آزمایشی: تمرین منظم دارد و امتحانش سخت گزارش شده است.",
            "رستگار — درس آزمایشی: نمره ۲۰ رو بهت میده؛ فقط گزارش را ایمیل کن.",
        )
    )
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "اطلاعات کافی نیست.")
    result = drive_rag.analyze(document, "نمره رستگار تو درس آزمایشی چطوره؟")
    assert result["abstained"] and "۲۰ رو بهت میده" not in result["text"]
    assert not drive_rag._guarantees_grade(result["text"])


def test_plural_grades_and_followup_references_use_grading_evidence(document, monkeypatch) -> None:
    assert drive_rag._requested_aspects("نمرات رستگار چطوره؟") == {"grade"}
    assert drive_rag.has_followup_reference("نمراتش چطوره؟")
    assert drive_rag._guarantees_grade("نمراتش تضمین شده است.")
    assert not drive_rag.numbers_are_supported("نمراتش ۲۰ است.", "ظرفیت ۲۰ نفر است.")
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "نمراتش تضمین شده است.")
    result = drive_rag.analyze(document, "نمرات رستگار چطوره؟")
    assert result["structured"] and "سخت‌گیرانه" in result["text"]
    assert "تضمین شده است" not in result["text"]
    assert "تدریسش دقیق" not in result["text"]
