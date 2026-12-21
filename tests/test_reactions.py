from __future__ import annotations

import asyncio
from types import SimpleNamespace

import EntekhabVahedBot as bot
import reactions
from retrieval import DataStore
from telegram.error import BadRequest


def test_teacher_reaction_uses_archive_humor_and_sentiment() -> None:
    store = DataStore(".")

    # تهرانیان آرشیو واقعیِ حاوی شوخی/ایموجی خنده دارد.
    assert reactions.reaction_for_query(store, "استاد تهرانیان چطوره؟", "پاسخ") == "😂"
    assert reactions.reaction_for_query(store, "این درس چند واحد است؟", "پاسخ") is None
    assert reactions.reaction_for_query(store, "استاد تهرانیان چطوره؟", None) is None


def test_reaction_is_applied_to_incoming_message() -> None:
    calls = []

    async def set_message_reaction(**kwargs):
        calls.append(kwargs)
        return True

    message = SimpleNamespace(chat_id=123, message_id=456)
    api = SimpleNamespace(set_message_reaction=set_message_reaction)

    asyncio.run(bot._react_to_message(message, api, "😂"))

    assert calls == [{"chat_id": 123, "message_id": 456, "reaction": ["😂"]}]


def test_reaction_permission_failure_does_not_escape_handler() -> None:
    async def forbidden(**_kwargs):
        raise BadRequest("not enough rights")

    message = SimpleNamespace(chat_id=123, message_id=456)
    asyncio.run(
        bot._react_to_message(message, SimpleNamespace(set_message_reaction=forbidden), "😬")
    )
