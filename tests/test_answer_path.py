"""قرارداد مسیر پاسخ: کاربر فقط تحلیل مدل را می‌گیرد، نه پاسخ آماده‌ی داده."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import EntekhabVahedBot as bot
import prompts


class FakePlaceholder:
    def __init__(self, text: str) -> None:
        self.text = text
        self.deleted = 0

    async def delete(self) -> None:
        self.deleted += 1


class FakeMessage:
    def __init__(self, text: str) -> None:
        self.text = text
        self.chat = SimpleNamespace(type="private", id=100, send_action=_noop)
        self.chat_id = 100
        self.message_id = 10
        self.from_user = SimpleNamespace(id=7)
        self.reply_to_message = None
        self.placeholders: list[FakePlaceholder] = []

    async def reply_text(self, text: str, **kwargs: Any) -> FakePlaceholder:
        placeholder = FakePlaceholder(text)
        self.placeholders.append(placeholder)
        return placeholder

    @property
    def answers(self) -> list[str]:
        return [p.text for p in self.placeholders[1:]]


async def _noop(*_args: Any, **_kwargs: Any) -> None:
    return None


async def _no_replacement(*_args: Any) -> bool:
    return False


def _context() -> SimpleNamespace:
    return SimpleNamespace(
        user_data={},
        bot=SimpleNamespace(username="amoozeshbot", id=99, set_message_reaction=None),
    )


def _analysis(**overrides: Any) -> dict[str, Any]:
    base = {
        "ok": True,
        "text": "نتیجه: غلامیان انتخاب کم‌ریسک‌تری است.\n• درست‌تر نمره می‌دهد.",
        "reason": "ok",
        "model_failed": False,
        "provider": "local",
        "model": "gemma3:4b",
        "elapsed": 1.0,
        "meta": {"chars": 2500},
    }
    base.update(overrides)
    return base


def test_start_command_sends_no_data_keyboard(monkeypatch) -> None:
    sent: list[tuple[str, dict]] = []

    class Message(FakeMessage):
        async def reply_text(self, text: str, **kwargs: Any) -> FakePlaceholder:
            sent.append((text, kwargs))
            return FakePlaceholder(text)

    monkeypatch.setattr(bot, "_maybe_replacement", _no_replacement)
    asyncio.run(bot.start_command(SimpleNamespace(message=Message("/start")), _context()))

    assert sent, "‎/start باید پیام راهنما بفرستد"
    assert sent[0][1].get("reply_markup") is None, "منوی داده‌محور قدیمی نباید برگردد"
    assert "پاسخ فوری" not in sent[0][0]


def test_reply_is_model_analysis_without_quick_answer(monkeypatch) -> None:
    monkeypatch.setattr(bot, "_analyze_serialized", lambda *a, **kw: _analysis())
    monkeypatch.setattr(bot, "api_keyboard", lambda *a, **kw: None)
    message = FakeMessage("استاد غلامیان چطور است؟")

    asyncio.run(bot._handle_message_inner(SimpleNamespace(message=message), _context()))

    reply = message.answers[-1]
    assert "تحلیل مدل محلی" in reply
    assert "کم‌ریسک‌تری" in reply
    for leak in ("⚖️", "ارائه‌ی این ترم", "🎯 حکم داده", "📊 داده‌ی پایه", "پاسخ قطعی"):
        assert leak not in reply, f"پاسخ آماده‌ی داده نباید به کاربر برسد: {leak}"


def test_model_failure_is_honest_and_has_no_data(monkeypatch) -> None:
    monkeypatch.setattr(
        bot,
        "_analyze_serialized",
        lambda *a, **kw: _analysis(ok=False, text="", model_failed=True, reason="مدل بالا نیامد"),
    )
    monkeypatch.setattr(bot, "api_keyboard", lambda *a, **kw: None)
    message = FakeMessage("استاد غلامیان چطور است؟")

    asyncio.run(bot._handle_message_inner(SimpleNamespace(message=message), _context()))

    reply = message.answers[-1]
    assert prompts.MODEL_UNAVAILABLE_MESSAGE in reply
    assert "غلامیان" not in reply and "⚖️" not in reply


def test_out_of_data_question_gets_no_data_message(monkeypatch) -> None:
    monkeypatch.setattr(
        bot,
        "_analyze_serialized",
        lambda *a, **kw: _analysis(
            ok=False, text="", no_data=True, reason="برای این پرسش داده‌ای پیدا نشد"
        ),
    )
    monkeypatch.setattr(bot, "api_keyboard", lambda *a, **kw: None)
    message = FakeMessage("سیب زمینی چند؟")

    asyncio.run(bot._handle_message_inner(SimpleNamespace(message=message), _context()))

    assert prompts.NO_DATA_MESSAGE in message.answers[-1]


def test_placeholders_are_cleaned_up(monkeypatch) -> None:
    monkeypatch.setattr(bot, "_analyze_serialized", lambda *a, **kw: _analysis())
    monkeypatch.setattr(bot, "api_keyboard", lambda *a, **kw: None)
    message = FakeMessage("استاد غلامیان چطور است؟")

    asyncio.run(bot._handle_message_inner(SimpleNamespace(message=message), _context()))

    assert message.placeholders[0].text == "در حال بررسی…"
    assert message.placeholders[0].deleted == 1
