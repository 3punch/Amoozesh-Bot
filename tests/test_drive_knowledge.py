"""Private Drive sync, source isolation, retrieval and queue safety (all offline)."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import api_llm
import EntekhabVahedBot as bot
import llm
import pytest
import resilience
from knowledge import drive_rag
from scripts import sync_drive_knowledge as sync

FILE_ID = "fixture_file_12345"
DOCUMENT = """دانش‌نامه آزمایشی
====================
بخش الف) چارت درسی
====================
--- الف-۱) درس‌های پایه ---
- ساختمان داده ۱: ۳ واحد؛ پیش‌نیاز آن مبانی برنامه‌سازی است.
- ساختمان داده ۲: ۴ واحد؛ پیش‌نیاز آن ساختمان داده ۱ است.
- ریاضی گسسته: ۳ واحد؛ پیش‌نیاز آن ریاضی عمومی است.

بخش ب) درس‌های ارائه‌شده
====================
ساختمان داده ۲:
- استاد نوروزی، زمان کلاس دوشنبه ۱۰:۳۰، ظرفیت ۲۵ نفر، ورودی ۱۴۰۳.
- استاد شریفی، زمان کلاس سه‌شنبه ۱۲:۰۰، ظرفیت ۲۰ نفر، ورودی ۱۴۰۴.

بخش ج) تجربه‌های دانشجویان
====================
--- استاد نوروزی ---
- برخی دانشجویان می‌گویند نمره‌دهی استاد نوروزی منصفانه است.
- بعضی دانشجویان از سرعت تدریس استاد نوروزی ناراضی بودند.
--- استاد شریفی ---
- دانشجویان درباره استاد شریفی گزارش کافی ثبت نکرده‌اند.
"""


class FakeResponse:
    def __init__(self, *, status: int = 200, payload: Any = None, data: bytes = b""):
        self.status_code = status
        self.payload = payload
        self.data = data
        self.closed = False

    def json(self) -> Any:
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload

    def iter_content(self, chunk_size: int):
        for start in range(0, len(self.data), chunk_size):
            yield self.data[start : start + chunk_size]

    def close(self) -> None:
        self.closed = True


class FakeSession:
    def __init__(self, responses: list[FakeResponse]):
        self.responses = responses
        self.calls: list[tuple[str, dict]] = []

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


def metadata(data: bytes, **overrides: Any) -> dict:
    value = {
        "id": FILE_ID,
        "mimeType": "text/plain",
        "size": str(len(data)),
        "modifiedTime": "2026-12-31T00:00:00Z",
        "capabilities": {"canDownload": True},
    }
    value.update(overrides)
    return value


def session_for(data: bytes, **overrides: Any) -> FakeSession:
    return FakeSession([FakeResponse(payload=metadata(data, **overrides)), FakeResponse(data=data)])


def test_service_account_uses_read_only_drive_scope(monkeypatch) -> None:
    from google.auth.transport import requests as google_requests
    from google.oauth2 import service_account

    recorded: dict[str, Any] = {}
    credentials = object()
    session = object()

    def make_credentials(info: dict, scopes: list[str]) -> object:
        recorded["info"] = info
        recorded["scopes"] = scopes
        return credentials

    monkeypatch.setattr(service_account.Credentials, "from_service_account_info", make_credentials)
    monkeypatch.setattr(google_requests, "AuthorizedSession", lambda value: session)
    info = {"type": "service_account", "token_uri": "https://oauth2.googleapis.com/token"}
    assert sync.create_session(json.dumps(info)) is session
    assert recorded["info"] == info
    assert recorded["scopes"] == ["https://www.googleapis.com/auth/drive.readonly"]


def test_drive_download_and_atomic_private_write(tmp_path: Path) -> None:
    data = ("\ufeff" + DOCUMENT).encode("utf-8")
    session = session_for(data)
    text, info = sync.download_document(session, FILE_ID)
    assert text == DOCUMENT
    assert info["size"] == str(len(data))
    assert all(url == f"{sync.DRIVE_FILES_URL}/{FILE_ID}" for url, _ in session.calls)
    assert session.calls[0][1]["params"]["supportsAllDrives"] == "true"
    assert session.calls[1][1]["params"]["alt"] == "media"
    assert session.calls[1][1]["stream"] is True

    target = tmp_path / ".state" / "knowledge.txt"
    sync.write_document(target, text)
    assert target.read_text(encoding="utf-8") == DOCUMENT
    if os.name != "nt":
        assert target.stat().st_mode & 0o777 == 0o600
    assert list(target.parent.glob(".drive-*")) == []


def test_failed_replace_keeps_previous_file(tmp_path: Path, monkeypatch) -> None:
    target = tmp_path / "document.txt"
    target.write_text("قبلی", encoding="utf-8")

    def fail_replace(*_args: Any) -> None:
        raise OSError("disk error")

    monkeypatch.setattr(sync.os, "replace", fail_replace)
    with pytest.raises(OSError):
        sync.write_document(target, DOCUMENT)
    assert target.read_text(encoding="utf-8") == "قبلی"
    assert list(tmp_path.glob(".drive-*")) == []


@pytest.mark.parametrize(
    "override",
    [
        {"id": "wrong_file_id"},
        {"mimeType": "application/pdf"},
        {"size": "0"},
        {"size": str(sync.MAX_FILE_BYTES + 1)},
        {"size": "not-a-number"},
        {"capabilities": {"canDownload": False}},
    ],
)
def test_download_rejects_invalid_metadata(override: dict) -> None:
    data = DOCUMENT.encode("utf-8")
    with pytest.raises(sync.SyncError):
        sync.download_document(session_for(data, **override), FILE_ID)


def test_download_rejects_truncated_invalid_or_html() -> None:
    with pytest.raises(sync.SyncError, match="ناقص"):
        sync.download_document(session_for(b"short", size="100"), FILE_ID)
    with pytest.raises(sync.SyncError, match="UTF-8"):
        sync.download_document(session_for(b"\xff\xfe\xff"), FILE_ID)
    with pytest.raises(sync.SyncError, match="HTML"):
        sync.download_document(session_for(b"<!doctype html><html>not a document</html>"), FILE_ID)


def test_id_and_auth_errors_do_not_expose_secret(capsys, monkeypatch, tmp_path: Path) -> None:
    with pytest.raises(sync.SyncError):
        sync.download_document(FakeSession([]), "../../not-an-id")
    with pytest.raises(sync.SyncError):
        sync.create_session("not-json")
    with pytest.raises(sync.SyncError):
        sync.create_session(json.dumps({"type": "service_account", "token_uri": "https://bad"}))

    secret = "private-key-DO-NOT-PRINT"
    session = FakeSession([FakeResponse(status=403)])
    monkeypatch.setenv("GOOGLE_DRIVE_FILE_ID", FILE_ID)
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", secret)
    monkeypatch.setenv("DRIVE_KNOWLEDGE_PATH", str(tmp_path / "document.txt"))
    monkeypatch.setattr(sync, "create_session", lambda _secret: session)
    assert sync.main() == 1
    output = capsys.readouterr().out
    assert secret not in output and FILE_ID not in output
    assert "403" in output
    assert not (tmp_path / "document.txt").exists()


def test_sync_main_only_prints_metadata(tmp_path: Path, monkeypatch, capsys) -> None:
    data = DOCUMENT.encode("utf-8")
    target = tmp_path / "private.txt"
    monkeypatch.setenv("GOOGLE_DRIVE_FILE_ID", FILE_ID)
    monkeypatch.setenv("GOOGLE_SERVICE_ACCOUNT_JSON", "secret-marker")
    monkeypatch.setenv("DRIVE_KNOWLEDGE_PATH", str(target))
    monkeypatch.setattr(sync, "create_session", lambda _secret: session_for(data))
    assert sync.main() == 0
    out = capsys.readouterr().out
    assert "secret-marker" not in out and DOCUMENT not in out and FILE_ID not in out
    assert target.read_text(encoding="utf-8") == DOCUMENT
    assert "GOOGLE_SERVICE_ACCOUNT_JSON" not in os.environ


def test_unconfigured_source_defaults_to_snapshot_in_fresh_process() -> None:
    root = Path(__file__).resolve().parents[1]
    removed = {"KNOWLEDGE_SOURCE", "DRIVE_KNOWLEDGE_PATH", "MODEL_NAME", "API_KEY", "DAHL_API_KEY"}
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in removed and not key.startswith("GOOGLE_")
    }
    env["TELEGRAM_BOT_TOKEN"] = "123:offline-test"
    env["QUOTA_PERSIST"] = "0"
    script = """
from unittest.mock import patch
import EntekhabVahedBot as bot
assert bot.KNOWLEDGE_SOURCE == 'drive'
assert bot.STORE is None
assert not bot.can_offer_api()
bot.initialize_knowledge()
assert len(bot.DRIVE_DOCUMENT.chunks) > 100
with patch.object(bot.llm, 'generate', return_value='پیش‌نیاز ریاضی عمومی ۲، ریاضی عمومی ۱ است.'):
    result = bot._analyze_serialized(None, 'پیش نیاز ریاضی عمومی ۲ چیست؟', 'local')
assert result['ok'] and result['model'] == 'gemma3:4b'
"""
    # Both the interpreter and the inline test program are trusted test inputs.
    result = subprocess.run(  # noqa: S603
        [sys.executable, "-c", script],
        cwd=root,
        env=env,
        text=True,
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr


def test_checked_in_snapshot_is_the_default_and_searchable(monkeypatch) -> None:
    root = Path(__file__).resolve().parents[1]
    assert drive_rag.DEFAULT_PATH == "knowledge/drive_knowledge.txt"
    monkeypatch.chdir(root)
    monkeypatch.delenv("DRIVE_KNOWLEDGE_PATH", raising=False)
    monkeypatch.setattr(bot, "KNOWLEDGE_SOURCE", "drive")
    monkeypatch.setattr(bot, "DRIVE_DOCUMENT", None)
    bot.initialize_knowledge()
    assert bot.DRIVE_DOCUMENT is not None
    assert len(bot.DRIVE_DOCUMENT.chunks) > 100
    question = "پیش نیاز ریاضی عمومی ۲ چیست؟"
    context, meta = bot.DRIVE_DOCUMENT.context(question)
    assert "ریاضی عمومی ۲: ۳ واحد؛ پیش‌نیاز: ریاضی عمومی ۱" in context
    assert meta["matches"] > 0
    messages: list[dict] = []

    def generate(prompt: list[dict], **_kwargs: Any) -> str:
        messages.extend(prompt)
        return "پیش‌نیاز ریاضی عمومی ۲، ریاضی عمومی ۱ است."

    monkeypatch.setattr(llm, "generate", generate)
    result = drive_rag.analyze(bot.DRIVE_DOCUMENT, question)
    assert result["ok"] is True
    assert "ریاضی عمومی ۲: ۳ واحد؛ پیش‌نیاز: ریاضی عمومی ۱" in messages[1]["content"]


def test_missing_configured_snapshot_fails_without_fallback(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(bot, "KNOWLEDGE_SOURCE", "drive")
    monkeypatch.setattr(bot, "DRIVE_DOCUMENT", None)
    monkeypatch.setenv("DRIVE_KNOWLEDGE_PATH", str(tmp_path / "missing.txt"))
    with pytest.raises(FileNotFoundError):
        bot.initialize_knowledge()
    assert bot.DRIVE_DOCUMENT is None


def test_retrieval_uses_relevant_course_and_professor() -> None:
    document = drive_rag.DriveDocument(DOCUMENT)
    context, meta = document.context("پیش‌نیاز ساختمان داده ۲ چیست؟")
    assert "ساختمان داده ۲: ۴ واحد" in context
    assert "پیش‌نیاز آن ساختمان داده ۱" in context
    assert meta["matches"] > 0 and meta["chars"] == len(context)

    context, _ = document.context("نمره استاد نوروزی چطور است؟")
    assert "نمره‌دهی استاد نوروزی منصفانه" in context
    assert "استاد شریفی گزارش کافی" not in context


def test_retrieval_normalizes_persian_arabic_letters() -> None:
    document = drive_rag.DriveDocument("- استاد آزاده کیانی: تدریس روان گزارش شده است.")
    context, _ = document.context("تدریس استاد ازاده كيانى چطور است؟")
    assert "آزاده کیانی" in context


def test_retrieval_fails_closed_for_unknown_subject_and_empty_file(tmp_path: Path) -> None:
    document = drive_rag.DriveDocument(DOCUMENT)
    context, _ = document.context("نمره استاد ناشناختهزرین چطور است؟")
    assert context == ""
    with pytest.raises((OSError, ValueError)):
        drive_rag.DriveDocument.from_path(tmp_path / "missing.txt")
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(ValueError):
        drive_rag.DriveDocument.from_path(empty)


def test_numeric_guard_normalizes_digits_and_rejects_invented_times() -> None:
    evidence = "ظرفیت ۲۵ نفر؛ ساعت ۱۰:۳۰، سال ۱۴۰۳ و کد ۰۰۱۲۳ است."
    assert drive_rag.numbers_are_supported("ظرفیت 25 و ساعت 10:30 است.", evidence)
    assert drive_rag.numbers_are_supported("کد 123 و سال 1403 است.", evidence)
    assert not drive_rag.numbers_are_supported("ظرفیت ۲۶ است.", evidence)
    assert not drive_rag.numbers_are_supported("ساعت ۱۰:۲۵ است.", evidence)
    assert not drive_rag.numbers_are_supported("کد ۱۲۳۴ است.", evidence)


def test_drive_analysis_only_supplies_document_as_user_data(monkeypatch) -> None:
    document = drive_rag.DriveDocument(DOCUMENT)
    captured: list = []

    def generate(messages: list, **_kwargs: Any) -> str:
        captured.extend(messages)
        return "پیش‌نیاز ساختمان داده ۲، ساختمان داده ۱ است."

    monkeypatch.setattr(llm, "generate", generate)
    result = drive_rag.analyze(document, "پیش‌نیاز ساختمان داده ۲ چیست؟")
    assert result["ok"] is True
    assert [message["role"] for message in captured] == ["system", "user"]
    assert "ساختمان داده ۲: ۴ واحد" in captured[1]["content"]
    assert "ساختمان داده ۲: ۴ واحد" not in captured[0]["content"]

    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "ظرفیت ۹۹۹ نفر است.")
    assert drive_rag.analyze(document, "ظرفیت ساختمان داده ۲ چند است؟")["ok"] is False
    monkeypatch.setattr(llm, "generate", lambda *_a, **_k: "پاسخ بلند " * 400)
    assert drive_rag.analyze(document, "پیش‌نیاز ساختمان داده ۲ چیست؟")["ok"] is False


def test_missing_or_unmatched_document_never_calls_model(monkeypatch) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("model must not be called")

    monkeypatch.setattr(llm, "generate", forbidden)
    assert drive_rag.analyze(None, "سؤال")["model_failed"] is True
    result = drive_rag.analyze(drive_rag.DriveDocument(DOCUMENT), "ناموجودزرین")
    assert result["no_data"] is True


def test_drive_mode_isolated_from_old_data_and_cloud(monkeypatch) -> None:
    document = drive_rag.DriveDocument(DOCUMENT)
    monkeypatch.setattr(bot, "KNOWLEDGE_SOURCE", "drive")
    monkeypatch.setattr(bot, "DRIVE_DOCUMENT", document)
    monkeypatch.setattr(bot, "STORE", None)
    monkeypatch.setattr(api_llm, "enabled", lambda: True)
    monkeypatch.setattr(
        llm, "generate", lambda *_a, **_k: "نمره‌دهی استاد نوروزی منصفانه گزارش شده است."
    )
    monkeypatch.setattr(bot.deep, "analyze", lambda *_a, **_k: pytest.fail("legacy data used"))
    monkeypatch.setattr(bot.fallback, "answer", lambda *_a, **_k: pytest.fail("legacy data used"))
    monkeypatch.setattr(bot, "_resolve_question", lambda *_a, **_k: pytest.fail("legacy data used"))
    assert bot.can_offer_api() is False
    assert bot._analyze_serialized(None, "نمره استاد نوروزی چطور است؟", "local")["ok"]
    assert bot._analyze_serialized(None, "نمره استاد نوروزی", "api")["model_failed"]

    sent: list[str] = []

    class Placeholder:
        async def delete(self) -> None:
            pass

    async def reply_text(text: str, **_kwargs: Any) -> Placeholder:
        sent.append(text)
        return Placeholder()

    async def send_action(_action: str) -> None:
        pass

    message = SimpleNamespace(
        text="نمره استاد نوروزی چطور است؟",
        chat=SimpleNamespace(send_action=send_action),
        reply_text=reply_text,
        from_user=SimpleNamespace(id=1),
    )
    context = SimpleNamespace(bot=SimpleNamespace(username="testbot"))
    update = SimpleNamespace(message=message)
    asyncio.run(bot._handle_message_inner(update, context))
    assert any("منصفانه" in text for text in sent)
    asyncio.run(bot.start_command(update, context))
    assert any("بر اساس دانش‌نامه" in text for text in sent)
    asyncio.run(
        bot._analysis_command_inner(
            update,
            SimpleNamespace(args=[]),
            "deep",
            question_override="نمره استاد نوروزی چطور است؟",
        )
    )
    assert sum("منصفانه" in text for text in sent) >= 2
    asyncio.run(
        bot._analysis_command_inner(
            update, SimpleNamespace(args=[]), "api", question_override="نمره استاد نوروزی چطور است؟"
        )
    )
    assert "تحلیل ابری غیرفعال است" in sent[-1]


def test_stale_cloud_callback_is_disabled_in_drive_mode(monkeypatch) -> None:
    monkeypatch.setattr(bot, "KNOWLEDGE_SOURCE", "drive")
    monkeypatch.setattr(bot, "STORE", None)
    monkeypatch.setattr(api_llm, "enabled", lambda: True)
    monkeypatch.setattr(bot, "recall_query", lambda *_a: pytest.fail("cloud path was entered"))
    edits: list[str] = []
    answered: list[bool] = []

    async def answer() -> None:
        answered.append(True)

    async def edit_message_text(text: str) -> None:
        edits.append(text)

    callback = SimpleNamespace(
        data="api:old", message=None, answer=answer, edit_message_text=edit_message_text
    )
    asyncio.run(bot.api_callback(SimpleNamespace(callback_query=callback), SimpleNamespace()))
    assert answered == [True]
    assert "تحلیل ابری غیرفعال است" in edits[0]


def test_startup_does_not_clear_pending_telegram_updates(monkeypatch) -> None:
    async def forbidden(**_kwargs: Any) -> None:
        pytest.fail("getUpdates must not be called before polling")

    app = SimpleNamespace(bot=SimpleNamespace(get_updates=forbidden))
    monkeypatch.setattr(bot, "RUN_DURATION_MINUTES", 0)
    monkeypatch.setattr(llm, "server_reachable", lambda: False)
    asyncio.run(bot.on_startup(app))
    assert bot.PENDING_BASELINE is None


def test_health_check_uses_drive_file_not_legacy_data(tmp_path: Path, monkeypatch) -> None:
    path = tmp_path / ".state" / "drive_knowledge.txt"
    path.parent.mkdir()
    path.write_text(DOCUMENT, encoding="utf-8")
    monkeypatch.setenv("KNOWLEDGE_SOURCE", "drive")
    monkeypatch.setenv("DRIVE_KNOWLEDGE_PATH", ".state/drive_knowledge.txt")
    logger = resilience.StructuredLogger(path=tmp_path / "events.jsonl")
    status = resilience.health_check(tmp_path, token_env=None, logger=logger)
    assert status.checks["data_files"] is True
    assert status.checks["knowledge_index"] is True
    path.unlink()
    status = resilience.health_check(tmp_path, token_env=None, logger=logger)
    assert status.checks["data_files"] is False


def test_health_check_uses_committed_snapshot_by_default(tmp_path: Path, monkeypatch) -> None:
    root = Path(__file__).resolve().parents[1]
    monkeypatch.delenv("KNOWLEDGE_SOURCE", raising=False)
    monkeypatch.delenv("DRIVE_KNOWLEDGE_PATH", raising=False)
    logger = resilience.StructuredLogger(path=tmp_path / "events.jsonl")
    status = resilience.health_check(
        root, token_env=None, heartbeat_path=tmp_path / "heartbeat.json", logger=logger
    )
    assert status.checks["data_files"] is True
    assert status.checks["knowledge_index"] is True


def test_default_health_does_not_accept_legacy_data_as_a_substitute(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.delenv("KNOWLEDGE_SOURCE", raising=False)
    monkeypatch.delenv("DRIVE_KNOWLEDGE_PATH", raising=False)
    for name in ("courses.xlsx", "professors.txt", "knowledge_base.txt", "curriculum.pdf"):
        (tmp_path / name).write_bytes(b"x" * 100)
    status = resilience.health_check(
        tmp_path,
        token_env=None,
        heartbeat_path=tmp_path / "heartbeat.json",
        logger=resilience.StructuredLogger(path=tmp_path / "events.jsonl"),
    )
    assert status.checks["data_files"] is False


def test_old_pending_message_is_not_discarded_by_startup(monkeypatch) -> None:
    monkeypatch.setattr(bot, "PENDING_BASELINE", None)
    monkeypatch.setattr(bot, "REPLACEMENT_AFTER_SECONDS", 86400)
    old = datetime.now(timezone.utc) - timedelta(hours=2)
    update = SimpleNamespace(update_id=100, message=SimpleNamespace(date=old))
    assert not bot.is_replacement_update(update, SimpleNamespace())
