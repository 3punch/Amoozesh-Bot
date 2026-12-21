from __future__ import annotations

import asyncio
from types import SimpleNamespace

import api_llm
import deep


def test_uncensored_local_mode_never_uses_cloud_fallback(monkeypatch) -> None:
    monkeypatch.setattr(deep, "UNCENSORED_LOCAL_ONLY", True)
    monkeypatch.setattr(api_llm, "enabled", lambda: True)
    monkeypatch.setattr(deep, "_local_ready", lambda: False)

    assert deep._uses_cloud("deep") is False
    assert deep._uses_cloud("local") is False
    assert deep._uses_cloud("api") is True


def test_legacy_deep_provider_can_still_use_cloud_fallback(monkeypatch) -> None:
    monkeypatch.setattr(deep, "UNCENSORED_LOCAL_ONLY", False)
    monkeypatch.setattr(api_llm, "enabled", lambda: True)
    monkeypatch.setattr(deep, "_local_ready", lambda: False)

    assert deep._uses_cloud("deep") is True


def test_startup_does_not_offer_cloud_as_uncensored_mode(monkeypatch) -> None:
    import EntekhabVahedBot as bot
    import llm

    async def no_updates(**_kwargs):
        return []

    app = SimpleNamespace(bot=SimpleNamespace(get_updates=no_updates))
    monkeypatch.setattr(bot, "MODEL_READY", False)
    monkeypatch.setattr(bot, "MODEL_SUMMARY", False)
    monkeypatch.setattr(bot, "DEEP_ENABLED", True)
    monkeypatch.setattr(bot, "RUN_DURATION_MINUTES", 0)
    monkeypatch.setattr(deep, "UNCENSORED_LOCAL_ONLY", True)
    monkeypatch.setattr(api_llm, "enabled", lambda: True)
    monkeypatch.setattr(llm, "server_reachable", lambda: False)

    asyncio.run(bot.on_startup(app))

    assert bot.MODEL_READY is False
