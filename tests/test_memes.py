from __future__ import annotations

import asyncio
from types import SimpleNamespace

import EntekhabVahedBot as bot
import memes


class FakeResponse:
    def __init__(self, payload=None, content: bytes = b"", content_type: str = "image/jpeg"):
        self._payload = payload
        self.content = content
        self.headers = {"Content-Type": content_type}

    def raise_for_status(self) -> None:
        return None

    def json(self):
        return self._payload


def _fake_get(mapping: dict[str, FakeResponse]):
    def get(url, **_kwargs):
        if url in mapping:
            return mapping[url]
        for suffix, response in mapping.items():
            if url.endswith(suffix):
                return response
        raise OSError(f"unexpected url: {url}")

    return get


def test_meme_matches_topic_and_prefers_relevant_title(monkeypatch) -> None:
    payload = {
        "memes": [
            {
                "title": "Random English meme",
                "url": "https://i.redd.it/random.png",
                "nsfw": False,
                "spoiler": False,
            },
            {
                "title": "امتحان میان‌ترم دانشگاه",
                "url": "https://i.redd.it/exam.jpg",
                "nsfw": False,
                "spoiler": False,
            },
            {
                "title": "بدون فیلتر",
                "url": "https://i.redd.it/nsfw.jpg",
                "nsfw": True,
                "spoiler": False,
            },
        ]
    }
    responses = {
        "/PersianMemes/25": FakeResponse(payload=payload),
        "https://i.redd.it/exam.jpg": FakeResponse(
            content=b"\xff\xd8\xff\xe0fake-jpeg", content_type="image/jpeg"
        ),
        "https://i.redd.it/random.png": FakeResponse(
            content=b"\x89PNGfake-png", content_type="image/png"
        ),
    }
    monkeypatch.setattr(memes, "MEME_SUBREDDITS", ("PersianMemes",))
    monkeypatch.setattr(memes, "_RECENT", [])
    monkeypatch.setattr(memes.requests, "get", _fake_get(responses))

    meme = memes.meme_for_query("استاد تهرانیان میانترم امتحان چطوره؟", "🤣")

    assert meme is not None
    assert meme.url == "https://i.redd.it/exam.jpg"
    assert "امتحان" in meme.caption
    assert meme.image.startswith(b"\xff\xd8\xff")


def test_meme_is_skipped_for_non_funny_reaction(monkeypatch) -> None:
    def fail_get(*_args, **_kwargs):
        raise AssertionError("network must not be called")

    monkeypatch.setattr(memes.requests, "get", fail_get)

    assert memes.meme_for_query("استاد تهرانیان چطوره؟", "👍") is None
    assert memes.meme_for_query("استاد تهرانیان چطوره؟", None) is None


def test_meme_returns_none_when_sources_fail(monkeypatch) -> None:
    def failing_get(*_args, **_kwargs):
        raise OSError("network down")

    monkeypatch.setattr(memes, "MEME_SUBREDDITS", ("PersianMemes",))
    monkeypatch.setattr(memes.requests, "get", failing_get)

    assert memes.meme_for_query("استاد تهرانیان چطوره؟", "🤣") is None


def test_send_meme_posts_photo_with_caption(monkeypatch) -> None:
    meme = memes.Meme(
        url="https://i.redd.it/exam.jpg",
        caption="😂 میم امتحان\n«استاد تهرانیان چطوره؟»",
        image=b"\xff\xd8\xff\xe0fake-jpeg",
        content_type="image/jpeg",
    )
    monkeypatch.setattr(memes, "meme_for_query", lambda query, emoji: meme)
    calls = []

    async def reply_photo(**kwargs):
        calls.append(kwargs)

    message = SimpleNamespace(reply_photo=reply_photo)
    asyncio.run(bot._send_meme(message, "استاد تهرانیان چطوره؟", "🤣"))

    assert calls == [{"photo": meme.image, "caption": meme.caption}]


def test_send_meme_failure_does_not_escape_handler(monkeypatch) -> None:
    monkeypatch.setattr(
        memes,
        "meme_for_query",
        lambda query, emoji: memes.Meme("url", "caption", b"img", "image/jpeg"),
    )

    async def reply_photo(**_kwargs):
        raise RuntimeError("telegram down")

    message = SimpleNamespace(reply_photo=reply_photo)
    asyncio.run(bot._send_meme(message, "استاد تهرانیان چطوره؟", "🤣"))
