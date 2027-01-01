"""Exercise the real Telegram application lifecycle with an offline Bot API."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace
from typing import Any

import EntekhabVahedBot as bot
import llm
import pytest
from knowledge.drive_rag import DriveDocument
from telegram.ext import ApplicationBuilder
from telegram.request import BaseRequest


class FakeTelegramRequest(BaseRequest):
    """Only the Telegram methods used by startup, one question and shutdown."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.delivered = False
        self.answer_sent = asyncio.Event()

    @property
    def read_timeout(self) -> float:
        return 2.0

    async def initialize(self) -> None:
        pass

    async def shutdown(self) -> None:
        pass

    async def do_request(self, url: str, method: str, request_data=None, **_kwargs):
        endpoint = url.rsplit("/", 1)[-1]
        params = dict(request_data.parameters) if request_data else {}
        self.calls.append((endpoint, params))
        if endpoint == "getMe":
            result: Any = {"id": 123, "is_bot": True, "first_name": "Test", "username": "testbot"}
        elif endpoint == "deleteWebhook":
            result = True
        elif endpoint == "getUpdates":
            await asyncio.sleep(0.01)
            if not self.delivered:
                self.delivered = True
                result = [
                    {
                        "update_id": 50,
                        "message": {
                            "message_id": 1,
                            "date": int(time.time()),
                            "chat": {"id": 5, "type": "private"},
                            "from": {"id": 5, "is_bot": False, "first_name": "Student"},
                            "text": "پیش‌نیاز ساختمان داده ۲ چیست؟",
                        },
                    }
                ]
            else:
                result = []
        elif endpoint == "sendMessage":
            text = params["text"]
            if "ساختمان داده ۱ است" in text:
                self.answer_sent.set()
            result = {
                "message_id": 2,
                "date": int(time.time()),
                "chat": {"id": 5, "type": "private"},
                "text": text,
            }
        elif endpoint in {"sendChatAction", "deleteMessage"}:
            result = True
        else:
            raise AssertionError(f"Unexpected Telegram method: {endpoint}")
        return 200, json.dumps({"ok": True, "result": result}, ensure_ascii=False).encode()


@pytest.mark.asyncio
async def test_drive_answer_and_graceful_rotation_with_real_telegram_application(monkeypatch):
    request = FakeTelegramRequest()
    builder = ApplicationBuilder().request(request).get_updates_request(request)
    monkeypatch.setattr(bot, "ApplicationBuilder", lambda: builder)
    monkeypatch.setattr(bot, "TELEGRAM_BOT_TOKEN", "123:offline-test")
    monkeypatch.setattr(bot, "KNOWLEDGE_SOURCE", "drive")
    monkeypatch.setattr(bot, "STORE", None)
    monkeypatch.setattr(
        bot,
        "DRIVE_DOCUMENT",
        DriveDocument("- ساختمان داده ۲: پیش‌نیاز آن ساختمان داده ۱ است."),
    )
    monkeypatch.setattr(llm, "MODEL_NAME", "gemma3:4b")
    ollama_requests: list[dict[str, Any]] = []

    class OllamaResponse:
        status_code = 200

        def json(self):
            return {
                "message": {"content": "پیش‌نیاز ساختمان داده ۲، ساختمان داده ۱ است."},
                "done_reason": "stop",
            }

    def ollama_post(url: str, *, json: dict, timeout: int):
        assert url == f"{llm.OLLAMA_HOST}/api/chat"
        assert timeout > 0
        ollama_requests.append(json)
        return OllamaResponse()

    monkeypatch.setattr(llm.requests, "post", ollama_post)
    app = bot.build_application()
    stopped: list[bool] = []

    await app.initialize()
    try:
        await app.updater.start_polling(drop_pending_updates=False)
        await app.start()
        await asyncio.wait_for(request.answer_sent.wait(), timeout=3)
        proxy = SimpleNamespace(updater=app.updater, stop_running=lambda: stopped.append(True))
        await asyncio.wait_for(bot.auto_stop(proxy, 0), timeout=3)
        assert stopped == [True]
        assert not app.updater.running
    finally:
        if app.updater.running:
            await app.updater.stop()
        if app.running:
            await app.stop()
        await app.shutdown()

    sent = [params["text"] for endpoint, params in request.calls if endpoint == "sendMessage"]
    assert any("🤖 تحلیل مدل محلی" in text and "ساختمان داده ۱ است" in text for text in sent)
    assert len(ollama_requests) == 1 and ollama_requests[0]["model"] == "gemma3:4b"
    messages = ollama_requests[0]["messages"]
    assert [message["role"] for message in messages] == ["system", "user"]
    assert "ساختمان داده ۲: پیش‌نیاز" in messages[1]["content"]
    offsets = [
        params.get("offset") for endpoint, params in request.calls if endpoint == "getUpdates"
    ]
    assert offsets and all(str(offset) != "-1" for offset in offsets)
    webhook_calls = [params for endpoint, params in request.calls if endpoint == "deleteWebhook"]
    assert webhook_calls and all(not params.get("drop_pending_updates") for params in webhook_calls)
