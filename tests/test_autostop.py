from __future__ import annotations

import asyncio
from types import SimpleNamespace

import EntekhabVahedBot as bot


def test_auto_stop_stops_polling_loop(monkeypatch) -> None:
    stopped: list[bool] = []

    async def no_wait(_seconds: float) -> None:
        return None

    monkeypatch.setattr(bot.asyncio, "sleep", no_wait)
    monkeypatch.setattr(bot, "ACTIVE_ANALYSES", 0)

    app = SimpleNamespace(stop_running=lambda: stopped.append(True))
    asyncio.run(bot.auto_stop(app, 0))

    assert stopped == [True]


def test_auto_stop_stops_polling_before_shutdown(monkeypatch) -> None:
    events: list[str] = []

    async def no_wait(_seconds: float) -> None:
        return None

    async def stop_updater() -> None:
        events.append("polling stopped")

    monkeypatch.setattr(bot.asyncio, "sleep", no_wait)
    monkeypatch.setattr(bot, "ACTIVE_ANALYSES", 0)
    app = SimpleNamespace(
        updater=SimpleNamespace(running=True, stop=stop_updater),
        stop_running=lambda: events.append("application stopped"),
    )
    asyncio.run(bot.auto_stop(app, 0))
    assert events == ["polling stopped", "application stopped"]
