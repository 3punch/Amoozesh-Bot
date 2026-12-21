from __future__ import annotations

import asyncio
from types import SimpleNamespace

import EntekhabVahedBot as bot
from telegram import ReplyKeyboardMarkup


class FakeMessage:
    def __init__(self, text: str) -> None:
        self.text = text
        self.chat = SimpleNamespace(type="private", id=100)
        self.chat_id = 100
        self.message_id = 10
        self.from_user = SimpleNamespace(id=7)
        self.sent: list[tuple[str, dict]] = []

    async def reply_text(self, text: str, **kwargs):
        self.sent.append((text, kwargs))
        return SimpleNamespace(delete=lambda: None)


async def _no_replacement(*_args) -> bool:
    return False


def test_private_start_shows_persistent_analysis_keyboard(monkeypatch) -> None:
    monkeypatch.setattr(bot, "MODEL_READY", True)
    monkeypatch.setattr(bot, "MODEL_SUMMARY", False)
    monkeypatch.setattr(bot, "DEEP_ENABLED", True)
    message = FakeMessage("/start")
    update = SimpleNamespace(message=message)
    context = SimpleNamespace(user_data={}, bot=SimpleNamespace(username="amoozeshbot"))
    monkeypatch.setattr(bot, "_maybe_replacement", _no_replacement)

    asyncio.run(bot.start_command(update, context))

    markup = message.sent[0][1]["reply_markup"]
    assert isinstance(markup, ReplyKeyboardMarkup)
    assert markup.keyboard[0][0].text == bot.UNCENSORED_MENU_BUTTON
    assert "دکمه‌ی پایین چت" in message.sent[0][0]


def test_menu_button_prompts_and_next_message_runs_deep(monkeypatch) -> None:
    monkeypatch.setattr(bot, "MODEL_READY", True)
    monkeypatch.setattr(bot, "MODEL_SUMMARY", False)
    monkeypatch.setattr(bot, "DEEP_ENABLED", True)
    context = SimpleNamespace(
        user_data={}, bot=SimpleNamespace(username="amoozeshbot", id=99), args=[]
    )
    monkeypatch.setattr(bot, "_maybe_replacement", _no_replacement)

    menu_message = FakeMessage(bot.UNCENSORED_MENU_BUTTON)
    asyncio.run(bot._handle_message_inner(SimpleNamespace(message=menu_message), context))
    assert bot.UNCENSORED_WAIT_KEY in context.user_data
    assert "سؤال درباره‌ی استاد یا درس" in menu_message.sent[0][0]

    captured: list[tuple[str, str]] = []

    async def fake_deep(_update, _context, kind, question_override=None):
        captured.append((kind, question_override))

    monkeypatch.setattr(bot, "_deep_command_inner", fake_deep)
    question = "استاد تهرانیان چطوره؟"
    question_message = FakeMessage(question)
    asyncio.run(bot._handle_message_inner(SimpleNamespace(message=question_message), context))

    assert captured == [("deep", question)]
    assert bot.UNCENSORED_WAIT_KEY not in context.user_data
