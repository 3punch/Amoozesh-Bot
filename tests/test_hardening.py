"""رگرسیونِ سخت‌سازی نهایی: پوشش استادانِ ایندکس، حل نام کوتاه درس، و پوشش Dockerfile.

همه‌ی داده‌ها ساختگی/گمنام‌اند (هیچ مکالمه‌ی واقعی دانشجو یا شاهد خصوصی این‌جا نیست).
این تست‌ها سه ریسکِ تأییدشده را قفل می‌کنند:
    ۱) استادانِ فقط-ایندکس باید شناسایی شوند؛ استادِ ناشناخته ⇒ روشن‌سازی/خودداری، نه مدل.
    ۲) نام کوتاه/مبهم درس در پرسش مجاز بودن/پیش‌نیاز ⇒ حل در جدول یا روشن‌سازی، نه مدل.
    ۳) Dockerfile باید همه‌ی ماژول‌های زمان‌اجرا (از جمله ایمپورت‌های تنبل) و داده‌ها را کپی کند.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import deep  # noqa: E402
import distilled  # noqa: E402
import fallback  # noqa: E402
import prompts  # noqa: E402
from knowledge import rag  # noqa: E402
from scripts.eval_accuracy import build_synthetic_store  # noqa: E402

# ---------------------------------------------------------------- داده‌ی ساختگی
# «استاد ج پوششی» عمداً فقط در claims_index است و در professors.txt نیست (بازتولید
# شکافِ پوششِ واقعی). دو درس «بهینه سازی …» برای ابهام، و «پردازش سیگنال های نمونه»
# برای نام کوتاه استفاده می‌شوند. هیچ نام/متن واقعی دانشجو این‌جا نیست.
SYN = {
    "professors": {
        "استاد الف نمونه": [
            "نمره دهی استاد الف نمونه منصفانه بود.",
            "حضور غیاب استاد الف نمونه جدی بود.",
        ],
        "استاد ب آزمایشی": [
            "تدریس استاد ب آزمایشی عالی بود.",
            # واژه‌ی «بهترین» در متن نظر این استاد است؛ پرسش عمومیِ «بهترین استاد
            # کیه؟» نباید شناسنامه‌ی او را به‌عنوان شاهد/پاسخ به مدل بدهد.
            "بهترین نمره را از استاد ب آزمایشی گرفتم.",
        ],
    },
    "knowledge_base": (
        "دروس ویژه دانشجویان ورودی 1404\n- پردازش سیگنال های نمونه - استاد الف نمونه\n"
    ),
    "courses": [
        {
            "نام درس": "پردازش سیگنال های نمونه",
            "استاد": "استاد الف نمونه",
            "ورودی مجاز به اخذ": "تمامی ورودی ها",
            "تعداد واحد نظری": 3,
            "تعداد واحد عملی": 0,
            "پیشنیاز درس": "درس پایه الف",
            "زمان امتحان": "",
        },
        {
            "نام درس": "بهینه سازی الف",
            "استاد": "استاد ب آزمایشی",
            "ورودی مجاز به اخذ": "تمامی ورودی ها",
            "تعداد واحد نظری": 3,
            "تعداد واحد عملی": 0,
            "پیشنیاز درس": "",
            "زمان امتحان": "",
        },
        {
            "نام درس": "بهینه سازی بتا",
            "استاد": "استاد ب آزمایشی",
            "ورودی مجاز به اخذ": "تمامی ورودی ها",
            "تعداد واحد نظری": 3,
            "تعداد واحد عملی": 0,
            "پیشنیاز درس": "",
            "زمان امتحان": "",
        },
    ],
    "claims_index": {
        "profiles": {
            "استاد الف نمونه": {
                "verified": [
                    {
                        "claim_id": "g1",
                        "professor": "استاد الف نمونه",
                        "aspect": "grading",
                        "claim": "نمره دهی استاد الف نمونه منصفانه بود",
                        "polarity": "positive",
                        "evidence": "direct",
                        "confidence": 0.9,
                        "status": "verified",
                        "source": {"message_id": 9001, "date": "2026-11-01"},
                    }
                ],
                "conflicting": [],
                "outdated": [],
                "conflicts": [],
            },
            "استاد ب آزمایشی": {"verified": [], "conflicting": [], "outdated": [], "conflicts": []},
            # فقط-ایندکس: نمره‌ی تازه دارد، امتحانِ تازه ندارد (فقط قدیمی).
            "استاد ج پوششی": {
                "verified": [
                    {
                        "claim_id": "g2",
                        "professor": "استاد ج پوششی",
                        "aspect": "grading",
                        "claim": "نمره دهی استاد ج پوششی منصفانه بود",
                        "polarity": "positive",
                        "evidence": "direct",
                        "confidence": 0.9,
                        "status": "verified",
                        "source": {"message_id": 9002, "date": "2026-11-02"},
                    },
                    # ادعای مقایسه‌ای که نام استاد دیگری را می‌آورد؛ در پرسش تک‌استادی
                    # نباید به‌عنوان شاهد این استاد سرو شود (نگهبان انتساب).
                    {
                        "claim_id": "g3",
                        "professor": "استاد ج پوششی",
                        "aspect": "grading",
                        "claim": "نمره استاد ب آزمایشی از استاد ج پوششی بهتر بود",
                        "polarity": "positive",
                        "evidence": "direct",
                        "confidence": 0.9,
                        "status": "verified",
                        "source": {"message_id": 9004, "date": "2026-11-03"},
                    },
                ],
                "conflicting": [],
                "outdated": [
                    {
                        "claim_id": "x2",
                        "professor": "استاد ج پوششی",
                        "aspect": "exam",
                        "claim": "امتحان استاد ج پوششی سخت بود",
                        "polarity": "negative",
                        "evidence": "direct",
                        "confidence": 0.9,
                        "status": "verified",
                        "source": {"message_id": 9003, "date": "2024-02-01"},
                    }
                ],
                "conflicts": [],
            },
        }
    },
}


class _Recorder:
    """مدل ساختگی که فقط فراخوانی‌ها را می‌شمارد و پرهیز صادقانه برمی‌گرداند."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, provider: str, messages: list[dict]) -> str:
        self.calls += 1
        return prompts.ABSTENTION_LINE + "\n• شاهد تأییدشده‌ای برای این جنبه ثبت نشده است."


@pytest.fixture()
def hard_store(tmp_path, monkeypatch):
    saved = (rag.DEFAULT_PATH, dict(rag._CACHE), distilled.PATH, distilled.CACHE)
    store = build_synthetic_store(SYN, tmp_path)
    rec = _Recorder()
    monkeypatch.setattr(deep, "_generate", rec)
    yield store, rec
    rag.DEFAULT_PATH, rag._CACHE, distilled.PATH, distilled.CACHE = saved


# ---------------------------------------------------------------- ۱) پوشش استادان


def test_index_only_professor_is_resolved(hard_store):
    store, _ = hard_store
    assert deep._names_in_query(store, "نمره دهی استاد ج پوششی چطوره؟") == ["استاد ج پوششی"]


def test_resolution_covers_every_indexed_professor(hard_store):
    store, _ = hard_store
    known = set(deep._known_professor_names(store))
    indexed = set(SYN["claims_index"]["profiles"])
    assert indexed <= known  # هیچ استادِ ایندکس بدون پوشش نمی‌ماند


def test_index_only_professor_without_aspect_evidence_abstains(hard_store):
    store, rec = hard_store
    result = deep.analyze(store, "امتحان استاد ج پوششی چطوره؟", provider="local")
    assert result.get("abstained") is True
    assert result.get("model_called") is False
    assert rec.calls == 0  # شاهدِ جنبه‌ی امتحان نیست ⇒ مدل صدا زده نمی‌شود


def test_index_only_professor_with_evidence_reaches_model(hard_store):
    store, rec = hard_store
    result = deep.analyze(store, "نمره دهی استاد ج پوششی چطوره؟", provider="local")
    assert rec.calls >= 1  # شاهدِ نمره هست ⇒ مدل واقعاً فراخوانی می‌شود
    assert result.get("abstained") is not True
    context, _meta = deep.build_deep_context(store, "نمره دهی استاد ج پوششی چطوره؟")
    assert "نمره دهی استاد ج پوششی منصفانه بود" in context


def test_index_only_professor_cross_attribution_withheld(hard_store):
    store, _ = hard_store
    context, _meta = deep.build_deep_context(store, "نمره دهی استاد ج پوششی چطوره؟")
    # ادعای مقایسه‌ای که نام «استاد ب آزمایشی» را می‌آورد نباید شاهدِ تک‌استادی شود.
    assert "بهتر بود" not in context


def test_unknown_professor_clarifies_without_model(hard_store):
    store, rec = hard_store
    result = deep.analyze(store, "استاد ناشناختهxyz چطوره؟", provider="local")
    assert result.get("clarification") is True
    assert result.get("model_called") is False
    assert rec.calls == 0  # شواهد ضعیف/بی‌ربط به مدل نمی‌رسد


@pytest.mark.parametrize(
    "query",
    [
        "بهترین استاد کیه؟",
        "استادهای این ترم کیا هستند؟",
        "Which professor is best?",
        "استاد های این ترم کیان؟",
        "استاد خوب کیه؟",
        "Who is the best professor?",
    ],
)
def test_generic_professor_questions_get_safe_clarification(hard_store, query):
    store, rec = hard_store
    result = deep.analyze(store, query, provider="local")
    # پرسش عمومیِ بدون نام مشخص ⇒ روشن‌سازی امن؛ نه انتخاب خودسرانه‌ی استاد، نه مدل.
    assert result.get("clarification") is True
    assert result.get("model_called") is False
    assert rec.calls == 0
    assert "کدام استاد یا درس" in result["text"]


def test_generic_question_serves_no_unrelated_nearest_profile(hard_store):
    store, _ = hard_store
    # واژه‌ی «بهترین» در نظرهای «استاد ب آزمایشی» هست؛ رفتار پیشین شناسنامه‌ی او
    # را به‌عنوان «نزدیک‌ترین شناسنامه» به مدل می‌داد. حالا هیچ پروفایل بی‌ربطی
    # نباید سرو شود (فقط استادِ صریحاً نام‌برده‌شده شاهد است).
    context, meta = deep.build_deep_context(store, "بهترین استاد کیه؟")
    assert "استاد ب آزمایشی" not in context
    assert meta["professors"] == []


@pytest.mark.parametrize(
    "query",
    [
        "نمره دهی استاد الف نمونه چطوره؟",
        "استاد الف نمونه چطوره؟",
        "استاد ب آزمایشی چطوره؟",
    ],
)
def test_named_professor_queries_still_work(hard_store, query):
    store, rec = hard_store
    result = deep.analyze(store, query, provider="local")
    # پرسش با نام صریح باید همچنان کار کند: استاد شناسایی و مدل فراخوانی شود.
    assert deep._names_in_query(store, query)
    assert rec.calls >= 1
    assert result.get("clarification") is not True


# ---------------------------------------------------------------- ۲) نام کوتاه درس


def test_resolve_course_candidates_unique_alias(hard_store):
    store, _ = hard_store
    assert store.resolve_course_candidates("آیا پردازش سیگنال برای ورودی ۱۴۰۴ مجازه؟") == [
        "پردازش سیگنال های نمونه"
    ]


def test_resolve_course_candidates_ambiguous(hard_store):
    store, _ = hard_store
    candidates = store.resolve_course_candidates("آیا بهینه سازی برای ورودی ۱۴۰۴ مجازه؟")
    assert set(candidates) == {"بهینه سازی الف", "بهینه سازی بتا"}


def test_resolve_course_candidates_unknown(hard_store):
    store, _ = hard_store
    assert store.resolve_course_candidates("آیا کوانتوم ساختگی برای ورودی ۱۴۰۴ مجازه؟") == []


def test_eligibility_short_alias_is_structured_without_model(hard_store):
    store, rec = hard_store
    result = deep.analyze(store, "آیا پردازش سیگنال برای ورودی ۱۴۰۴ مجازه؟", provider="local")
    assert result.get("structured") is True
    assert result.get("model_called") is False
    assert rec.calls == 0
    assert "مجاز است" in result["text"]  # حکم قطعی از جدول، نه مدل


def test_eligibility_short_alias_verdict_matches_table(hard_store):
    store, _ = hard_store
    # درس ویژه‌ی ورودی ۱۴۰۴ است ⇒ برای ۱۴۰۳ مجاز نیست (حکم از جدول رسمی).
    result = deep.analyze(store, "آیا پردازش سیگنال برای ورودی ۱۴۰۳ مجازه؟", provider="local")
    assert result.get("structured") is True
    assert "مجاز نیست" in result["text"]
    assert result.get("model_called") is False


def test_eligibility_ambiguous_course_clarifies_without_model(hard_store):
    store, rec = hard_store
    result = deep.analyze(store, "آیا بهینه سازی برای ورودی ۱۴۰۴ مجازه؟", provider="local")
    assert result.get("clarification") is True
    assert result.get("model_called") is False
    assert rec.calls == 0
    assert "بهینه سازی الف" in result["text"] and "بهینه سازی بتا" in result["text"]


def test_eligibility_unknown_course_clarifies_without_model(hard_store):
    store, rec = hard_store
    result = deep.analyze(store, "آیا کوانتوم ساختگی برای ورودی ۱۴۰۴ مجازه؟", provider="local")
    assert result.get("clarification") is True
    assert result.get("model_called") is False
    assert rec.calls == 0  # هویت درس حل‌نشده ⇒ هرگز مدل حکم نمی‌دهد


def test_eligibility_resolved_course_keeps_existing_model_path(hard_store):
    store, _ = hard_store
    # نام کامل توسط سازوکار رسمی حل می‌شود؛ دروازه نباید مسیر موجود را تغییر دهد.
    assert (
        deep._eligibility_gate(store, "آیا پردازش سیگنال های نمونه برای ورودی ۱۴۰۴ مجاز است؟")
        is None
    )


def test_prereq_unresolved_course_clarifies_not_model(hard_store):
    store, _ = hard_store
    facts = fallback.official_facts_answer(store, "پیش نیاز کوانتوم ساختگی چیه؟")
    assert facts is not None
    _text, kind = facts
    assert kind == "clarification"  # حقیقت رسمیِ درسِ حل‌نشده به مدل واگذار نمی‌شود


def test_units_unresolved_course_clarifies_not_model(hard_store):
    store, _ = hard_store
    facts = fallback.official_facts_answer(store, "کوانتوم ساختگی چند واحده؟")
    assert facts is not None
    _text, kind = facts
    assert kind == "clarification"


# ---------------------------------------------------------------- ۳) پوشش Dockerfile


def _local_import_closure(entry: str = "EntekhabVahedBot") -> tuple[set[str], set[str]]:
    """بستار ایمپورت‌های محلی (از جمله تنبل) با پیمایش ایستای منبع، جدا از sys.modules."""
    local_top = {p.stem for p in ROOT.glob("*.py")}
    local_pkg = {d.name for d in ROOT.iterdir() if d.is_dir() and (d / "__init__.py").exists()}
    pattern = re.compile(r"^\s*(?:from|import)\s+([A-Za-z_][\w]*)", re.M)

    def imports_of(path: Path) -> set[str]:
        return set(pattern.findall(path.read_text(encoding="utf-8")))

    required_top: set[str] = set()
    required_pkg: set[str] = set()
    seen: set[str] = set()
    stack = [entry]
    while stack:
        mod = stack.pop()
        if mod in seen:
            continue
        seen.add(mod)
        if mod in local_top:
            required_top.add(f"{mod}.py")
            sources = [ROOT / f"{mod}.py"]
        elif mod in local_pkg:
            required_pkg.add(mod)
            sources = list((ROOT / mod).glob("*.py"))
        else:
            continue
        for source in sources:
            stack.extend(nxt for nxt in imports_of(source) if nxt in local_top or nxt in local_pkg)
    return required_top, required_pkg


def _dockerfile_copied_sources() -> set[str]:
    copied: set[str] = set()
    for line in (ROOT / "Dockerfile").read_text(encoding="utf-8").splitlines():
        if line.startswith("COPY "):
            copied.update(line.split()[1:-1])  # آخرین توکن مقصد است
    return copied


def test_dockerfile_copies_every_runtime_module():
    required_top, required_pkg = _local_import_closure()
    copied = _dockerfile_copied_sources()
    # ایمپورت‌های تنبلِ شناخته‌شده باید در بستار باشند (رگرسیونِ شکافِ اصلی).
    assert "resilience.py" in required_top
    assert "knowledge" in required_pkg
    missing_top = sorted(required_top - copied)
    missing_pkg = sorted(required_pkg - copied)
    assert not missing_top, f"Dockerfile COPY missing modules: {missing_top}"
    assert not missing_pkg, f"Dockerfile COPY missing packages: {missing_pkg}"


def test_dockerfile_copies_runtime_data_files():
    copied = _dockerfile_copied_sources()
    # جدول‌های رسمی + ایندکس ادعا (CLAIM_RAG) + خلاصه‌ی تقطیرشده‌ی مسیر مدل.
    for data in (
        "courses.xlsx",
        "professors.txt",
        "knowledge_base.txt",
        "curriculum.pdf",
        "knowledge_index.json",
        "distilled_professors.json",
    ):
        assert data in copied, f"Dockerfile COPY missing data file: {data}"
