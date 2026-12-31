"""تست‌های ارتقای کیفیت: ناشناس‌سازی، بستر مکالمه، ادعا، RAG و پایداری ۲۴/۷."""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import resilience  # noqa: E402
from knowledge.anonymize import anonymize_sender, anonymize_text, has_pii  # noqa: E402
from knowledge.claims import (  # noqa: E402
    _canon_entity,
    build_index,
    extract_all,
    validate_claim,
)
from knowledge.conversation import ConversationMessage, context_block, load_conversation  # noqa: E402
from knowledge.rag import build_claim_context, claim_line, wanted_aspects  # noqa: E402
from knowledge.rag import load as load_index  # noqa: E402


class TestAnonymize(unittest.TestCase):
    def test_strips_student_pii(self):
        text = "سلام 09123456789 ایمیل ali@example.com blown @student_123 کد 1234567890"
        clean = anonymize_text(text)
        self.assertFalse(has_pii(clean))
        self.assertNotIn("09123456789", clean)
        self.assertNotIn("ali@example.com", clean)
        self.assertNotIn("@student_123", clean)

    def test_keeps_official_handles(self):
        clean = anonymize_text("فرم از @unni_news گرفته شد")
        self.assertIn("@unni_news", clean)
        self.assertFalse(has_pii(clean))

    def test_pseudonym_is_stable_and_one_way(self):
        a = anonymize_sender("علی", "12345")
        self.assertEqual(a, anonymize_sender("محمد", "12345"))
        self.assertNotIn("علی", a)
        self.assertTrue(a.startswith("user_"))


class TestConversation(unittest.TestCase):
    def test_reply_chain_and_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            export = Path(tmp) / "export.json"
            export.write_text(
                json.dumps(
                    {
                        "messages": [
                            {
                                "id": 10,
                                "type": "message",
                                "date": "2026-01-01T10:00:00",
                                "from": "",
                                "from_id": "u1",
                                "text": "استاد رضا کارگر چطوره؟",
                            },
                            {
                                "id": 11,
                                "type": "message",
                                "date": "2026-01-01T10:01:00",
                                "from": "",
                                "from_id": "u2",
                                "text": "خوبه نمره هم ۱۶ میده",
                                "reply_to_message_id": 10,
                            },
                        ]
                    },
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            msgs = {m.message_id: m for m in load_conversation(export)}
            child = msgs[11]
            self.assertEqual(len(child.ancestors), 1)
            self.assertEqual(child.ancestors[0]["id"], 10)
            self.assertEqual(child.thread_id, 10)
            self.assertEqual(child.source["message_id"], 11)
            self.assertEqual(child.source["date"], "2026-01-01")
            self.assertIn("استاد رضا کارگر", context_block(child))


class TestClaims(unittest.TestCase):
    def setUp(self):
        self.msg = ConversationMessage(
            message_id=42,
            date="2026-02-01",
            year="2026",
            sender="user_abcd",
            text="رسولی شنیدم بد نمره میده",
            reply_to=None,
            thread_id=42,
            depth=0,
            source={"export": "result.json", "message_id": 42, "date": "2026-02-01"},
        )
        self.names = {"حمید رسولی", "رضا کارگر"}

    def test_canonicalizes_titles_and_surnames(self):
        self.assertEqual(_canon_entity("استاد کارگر", self.names), "رضا کارگر")
        self.assertEqual(_canon_entity("رسولی", self.names), "حمید رسولی")
        self.assertIsNone(_canon_entity("ناشناس", self.names))
        self.assertIsNone(_canon_entity(" فلاح ", self.names))

    def test_question_claim_rejected(self):
        raw = {
            "professor": "رسولی",
            "aspect": "grading",
            "claim": "ترم پیش چطور نمره داد؟",
            "polarity": "neutral",
            "evidence": "direct",
            "confidence": 0.9,
        }
        self.assertIsNone(
            validate_claim(raw, self.msg, "ترم پیش چطور نمره داد؟", self.names, set())
        )

    def test_fabricated_number_rejected(self):
        raw = {
            "professor": "رسولی",
            "aspect": "grading",
            "claim": "نمره ۱۹ میده",
            "polarity": "negative",
            "evidence": "direct",
            "confidence": 0.9,
        }
        self.assertIsNone(validate_claim(raw, self.msg, "رسولی بد نمره میده", self.names, set()))

    def test_hearsay_confidence_not_over_penalized(self):
        raw = {
            "professor": "رسولی",
            "aspect": "grading",
            "claim": "رسولی شنیدم بد نمره میده",
            "polarity": "negative",
            "evidence": "hearsay",
            "confidence": 0.9,
        }
        claim = validate_claim(raw, self.msg, "رسولی شنیدم بد نمره میده", self.names, set())
        self.assertIsNotNone(claim)
        self.assertEqual(claim["status"], "verified")
        self.assertGreaterEqual(claim["confidence"], 0.7)
        self.assertEqual(claim["source"]["message_id"], 42)

    def test_checkpoint_resume(self):
        class FakeTeacher:
            def __init__(self):
                self.calls = 0

            def extract(self, block):
                self.calls += 1
                return [
                    {
                        "professor": "رسولی",
                        "aspect": "grading",
                        "claim": "رسولی بد نمره میده",
                        "polarity": "negative",
                        "evidence": "direct",
                        "confidence": 0.9,
                    }
                ]

        msgs = [
            ConversationMessage(
                message_id=i,
                date="2026-02-01",
                year="2026",
                sender="u",
                text="رسولی بد نمره میده " + "توضیح",
                reply_to=None,
                thread_id=i,
                depth=0,
                source={"export": "t", "message_id": i, "date": "2026-02-01"},
            )
            for i in (1, 2)
        ]
        keys = [("رسولی", "حمید رسولی")]
        with tempfile.TemporaryDirectory() as tmp:
            cp = Path(tmp) / "cp.jsonl"
            teacher = FakeTeacher()
            first = extract_all(msgs, teacher, keys, self.names, set(), checkpoint=cp)
            self.assertEqual(teacher.calls, 2)
            self.assertEqual(len(first), 2)  # هر پیام منبع مستقل است
            self.assertEqual({c["source"]["message_id"] for c in first}, {1, 2})
            teacher2 = FakeTeacher()
            second = extract_all(msgs, teacher2, keys, self.names, set(), checkpoint=cp)
            self.assertEqual(teacher2.calls, 0)
            self.assertEqual(len(second), 2)

    def test_build_index_marks_conflicts(self):
        pos = validate_claim(
            {
                "professor": "رسولی",
                "aspect": "grading",
                "claim": "رسولی نمره خوب میده",
                "polarity": "positive",
                "evidence": "direct",
                "confidence": 0.9,
            },
            self.msg,
            "رسولی نمره خوب میده",
            self.names,
            set(),
        )
        neg = validate_claim(
            {
                "professor": "رسولی",
                "aspect": "grading",
                "claim": "رسولی بد نمره میده",
                "polarity": "negative",
                "evidence": "direct",
                "confidence": 0.9,
            },
            self.msg,
            "رسولی بد نمره میده",
            self.names,
            set(),
        )
        idx = build_index([pos, neg], "qwen3.5:4b", "result.json")
        self.assertEqual(idx["counts"]["conflicts"], 1)
        self.assertEqual(len(idx["profiles"]["حمید رسولی"]["conflicts"]), 1)


class TestRAG(unittest.TestCase):
    def test_hot_reload_and_two_sided_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "knowledge_index.json"
            idx = {
                "schema_version": 2,
                "profiles": {
                    "حمید رسولی": {
                        "verified": [],
                        "conflicting": [
                            {
                                "claim_id": "a",
                                "status": "conflicting",
                                "aspect": "grading",
                                "polarity": "positive",
                                "confidence": 0.9,
                                "evidence": "direct",
                                "claim": "نمره خوب میده",
                                "source": {"date": "2026-02-01", "message_id": 1},
                            },
                            {
                                "claim_id": "b",
                                "status": "conflicting",
                                "aspect": "grading",
                                "polarity": "negative",
                                "confidence": 0.9,
                                "evidence": "hearsay",
                                "claim": "بد نمره میده",
                                "source": {"date": "2026-02-01", "message_id": 2},
                            },
                        ],
                        "conflicts": [{"aspect": "grading", "positive": ["a"], "negative": ["b"]}],
                        "unverified": [],
                        "outdated": [],
                    }
                },
            }
            self.assertEqual(load_index(path), {})
            path.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
            text, stats = build_claim_context("نمره دهی رسولی؟", ["حمید رسولی"], path=path)
            self.assertIn("تعارض", text)
            self.assertIn("نمره خوب میده", text)
            self.assertIn("بد نمره میده", text)
            self.assertIn("شنیده", text)
            self.assertEqual(stats["conflicts"], 1)

            # جایگزینی فایل بدون restart: تغییر بلافاصله دیده می‌شود
            idx["profiles"]["حمید رسولی"]["conflicts"] = []
            idx["profiles"]["حمید رسولی"]["verified"] = [
                {
                    "claim_id": "c",
                    "status": "verified",
                    "aspect": "grading",
                    "polarity": "positive",
                    "confidence": 0.95,
                    "evidence": "form",
                    "claim": "تجربهٔ تازه ۱۴۰۵",
                    "source": {"date": "2026-12-01", "message_id": 99},
                }
            ]
            path.write_text(json.dumps(idx, ensure_ascii=False), encoding="utf-8")
            os.utime(path, (time.time() + 2, time.time() + 2))
            text2, _ = build_claim_context("نمره دهی؟", ["حمید رسولی"], path=path)
            self.assertIn("تجربهٔ تازه", text2)
            self.assertNotIn("تعارض", text2)

    def test_aspects_and_labels(self):
        self.assertIn("grading", wanted_aspects("نمره دهیش چطوره؟"))
        self.assertIn(
            "تأییدنشده",
            claim_line({"claim": "x", "confidence": 0.2, "status": "unverified"}, "تأییدنشده"),
        )


class TestResilience(unittest.TestCase):
    def test_heartbeat_and_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            (base / "courses.xlsx").write_text("x" * 100, encoding="utf-8")
            (base / "professors.txt").write_text("x" * 100, encoding="utf-8")
            (base / "knowledge_base.txt").write_text("x" * 100, encoding="utf-8")
            (base / "curriculum.pdf").write_text("x" * 100, encoding="utf-8")
            hb = base / "heartbeat.json"
            status = resilience.health_check(
                base, heartbeat_path=hb, logger=resilience.StructuredLogger(base / "events.jsonl")
            )
            self.assertTrue(status.ok)
            self.assertTrue((base / "events.jsonl").is_file())
            self.assertFalse(resilience.is_heartbeat_stale(hb, max_age_seconds=900))
            self.assertTrue(resilience.is_heartbeat_stale(hb, max_age_seconds=-1))

    def test_instance_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bot.lock"
            first = resilience.InstanceLock(path)
            self.assertTrue(first.acquire())
            second = resilience.InstanceLock(path)
            self.assertFalse(second.acquire())
            first.release()
            self.assertTrue(second.acquire())
            second.release()

    def test_retry_and_circuit_breaker(self):
        calls = {"n": 0}

        def flaky():
            calls["n"] += 1
            if calls["n"] < 2:
                raise ValueError("tmp")
            return "ok"

        self.assertEqual(
            resilience.retry_with_backoff(flaky, attempts=3, base=0.01, exceptions=(ValueError,)),
            "ok",
        )
        cb = resilience.CircuitBreaker(fail_threshold=2, cooldown=0.1, clock=lambda: 0.0)
        cb.record_failure()
        self.assertFalse(cb.is_open)
        cb.record_failure()
        self.assertTrue(cb.is_open)
        self.assertEqual(cb.call(lambda: 1 / 0, fallback=lambda: "safe"), "safe")
        cb.cooldown = 0.0
        self.assertFalse(cb.is_open)


class TestDeepContextBudget(unittest.TestCase):
    """بودجه‌ی زمینه‌ی حالت مدل: بدون بریدن وسط جمله‌ی نظرها.

    اجرای واقعی Actions با DEEP_CONTEXT_CHARS=7000 کار می‌کند؛ همان مقدار این‌جا
    هم آزمایش می‌شود تا رگرسیون «بریده‌شدن متن کامل نظرها» دوباره پیش نیاید.
    """

    @classmethod
    def setUpClass(cls):
        from retrieval import DataStore

        cls.store = DataStore(str(ROOT))

    def _build(self, budget: int, query: str = "غلامیان یا تهرانیان؟"):
        import deep

        original = deep.DEEP_CONTEXT_CHARS
        try:
            deep.DEEP_CONTEXT_CHARS = budget
            return deep.build_deep_context(self.store, query)
        finally:
            deep.DEEP_CONTEXT_CHARS = original

    def test_stays_within_budget_and_never_cuts_a_comment(self):
        for budget in (1500, 4000, 7000, 14000):
            with self.subTest(budget=budget):
                context, meta = self._build(budget)
                self.assertLessEqual(len(context), budget)
                self.assertNotIn("ادامه‌ی متن بریده شد", context)
                stats = meta["comments"]
                self.assertEqual(stats["included"] + stats["omitted"], stats["total"])

    def test_includes_full_detailed_comment_with_production_budget(self):
        context, meta = self._build(7000)
        gholamian = next(x for x in self.store.professors if "غلامیان" in x.norm_name)
        longest = max(gholamian.comments, key=len)
        self.assertGreater(len(longest), 800)
        self.assertIn(longest, context)
        self.assertGreaterEqual(meta["comments"]["included"], 1)

    def test_shorter_context_cuts_on_section_boundary(self):
        """زمینه‌ی کوتاه‌شده‌ی تلاش دوم هم نباید وسط جمله‌ی نظرها را ببرد."""
        import deep

        context = "## الف\n" + ("الف " * 60) + "\n\n## ب\n" + ("ب " * 200)
        short = deep.shorter_context(context, 0.5)
        self.assertLess(len(short), len(context))
        self.assertLessEqual(len(short), len(context) // 2)
        # ادامه‌ی متن از سر یک بخش کامل شروع می‌شود، نه وسط جمله
        self.assertTrue(context[len(short) :].lstrip().startswith("## "))

    def test_keeps_structured_facts_in_tiny_budget(self):
        context, meta = self._build(600)
        self.assertLessEqual(len(context), 600)
        self.assertIn("نظر مثبت:", context)
        self.assertEqual(meta["comments"]["included"], 0)


class TestPollingRetryRebuildsApplication(unittest.TestCase):
    """پس از هر قطعی polling باید Application تازه ساخته شود.

    `run_polling()` در پایان کار event loop را می‌بندد؛ استفاده‌ی دوباره از همان
    نمونه با «Event loop is closed» شکست می‌خورد و retry عملاً بی‌اثر می‌شد.
    """

    def test_each_attempt_gets_a_fresh_application(self):
        import EntekhabVahedBot as bot

        attempts = []

        class App:
            def __init__(self, index: int):
                self.index = index
                self.used = False

            def run_polling(self, **kwargs):
                if self.used:  # همان خطای واقعی PTB روی نمونه‌ی تکراری
                    raise RuntimeError("Event loop is closed")
                self.used = True
                attempts.append(self.index)
                if self.index < 3:
                    raise RuntimeError("network down")
                return None

        sleeps = []
        original_sleep = bot.time.sleep
        bot.time.sleep = lambda seconds: sleeps.append(seconds)
        try:
            bot._run_polling_with_retries(lambda: App(len(attempts) + 1), attempts=5)
        finally:
            bot.time.sleep = original_sleep

        self.assertEqual(attempts, [1, 2, 3])
        self.assertEqual(len(sleeps), 2)


class TestAutoAnalysis(unittest.TestCase):
    def test_retry_with_shorter_context_without_weakening_verification(self):
        import deep
        from retrieval import DataStore

        store = DataStore(ROOT)
        seen: list[int] = []

        def fake_generate(provider, messages):
            seen.append(len(messages[0]["content"]))
            if len(seen) == 1:
                return "نتیجه: ساعت ۱۲:۳۴ کلاس است و امتیاز ۱۹ از ۱۰ دارد"
            return (
                "نتیجه: بر اساس نظرات ثبت‌شده، تجربهٔ دانشجویان دربارهٔ این استاد "
                "متفاوت است و جزئیات مستند در داده‌ی پایه آمده است."
            )

        original = deep._generate
        deep._generate = fake_generate
        try:
            result = deep.analyze(store, "استاد غلامیان چطوره؟", provider="local")
        finally:
            deep._generate = original
        self.assertEqual(len(seen), 2)
        self.assertTrue(result["ok"], result.get("reason"))
        self.assertLess(seen[1], seen[0])


if __name__ == "__main__":
    unittest.main()
