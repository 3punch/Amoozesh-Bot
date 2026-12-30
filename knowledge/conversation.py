"""بازسازی بستر مکالمه از اکسپورت تلگرام با حفظ reply chain و ناشناس‌سازی.

پیام‌های تلگرام ۶۴٪ شان پاسخ به پیام دیگری‌اند؛ بدون والد و ریشهٔ بحث،
«ایشون»، «این درس» و پاسخ به پرسش قبلی قابل فهم نیستند.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from knowledge.anonymize import anonymize_sender, anonymize_text


def text_of(message: dict) -> str:
    value = message.get("text", "")
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        parts = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and isinstance(item.get("text"), str):
                parts.append(item["text"])
        return "".join(parts)
    return ""


@dataclass
class ConversationMessage:
    message_id: int
    date: str
    year: str
    sender: str
    text: str                      # ناشناس‌سازی‌شده
    reply_to: int | None
    thread_id: int                 # ریشهٔ زنجیرهٔ پاسخ‌ها
    depth: int
    ancestors: list[dict] = field(default_factory=list)   # والد به بالا تا ۳ سطح
    thread_recent: list[dict] = field(default_factory=list)
    source: dict = field(default_factory=dict)


def _parse_date(date_str: str) -> datetime | None:
    try:
        return datetime.fromisoformat(date_str[:19])
    except (ValueError, TypeError):
        return None


def load_conversation(export_path: str | Path, max_ancestors: int = 3, recent_per_thread: int = 3) -> list[ConversationMessage]:
    with Path(export_path).open(encoding="utf-8") as handle:
        data = json.load(handle)
    raw = data.get("messages", [])
    by_id = {m["id"]: m for m in raw if isinstance(m, dict) and "id" in m}

    def clean(m: dict) -> dict:
        return {
            "id": m.get("id"),
            "date": str(m.get("date", ""))[:10],
            "sender": anonymize_sender(str(m.get("from", "")), str(m.get("from_id", ""))),
            "text": anonymize_text(text_of(m)).replace("\n", " ")[:600],
            "reply_to": m.get("reply_to_message_id"),
        }

    def root_of(mid: int) -> tuple[int, int]:
        seen: set[int] = set()
        cur = mid
        depth = 0
        while True:
            if cur in seen:
                return mid, 0
            seen.add(cur)
            parent = by_id.get(cur, {}).get("reply_to_message_id")
            if not parent or parent not in by_id:
                return cur, depth
            cur = parent
            depth += 1
            if depth > 30:
                return cur, depth

    thread_members: dict[int, list[dict]] = {}
    result: list[ConversationMessage] = []
    for msg in raw:
        if not isinstance(msg, dict) or msg.get("type") != "message":
            continue
        body = anonymize_text(text_of(msg))
        if len(body.strip()) < 12:
            continue
        mid = msg["id"]
        root, depth = root_of(mid)
        ancestors: list[dict] = []
        cur = msg.get("reply_to_message_id")
        seen: set[int] = {mid}
        while cur and cur in by_id and len(ancestors) < max_ancestors and cur not in seen:
            seen.add(cur)
            ancestors.append(clean(by_id[cur]))
            cur = by_id[cur].get("reply_to_message_id")
        item = clean(msg)
        item["text"] = body.replace("\n", " ")
        thread_members.setdefault(root, []).append(item)
        result.append(
            ConversationMessage(
                message_id=mid,
                date=str(msg.get("date", ""))[:10],
                year=str(msg.get("date", ""))[:4],
                sender=item["sender"],
                text=item["text"],
                reply_to=msg.get("reply_to_message_id"),
                thread_id=root,
                depth=depth,
                ancestors=ancestors,
                source={
                    "export": Path(export_path).name,
                    "message_id": mid,
                    "date": str(msg.get("date", ""))[:10],
                    "reply_to": msg.get("reply_to_message_id"),
                    "thread_id": root,
                },
            )
        )

    # برای هر پیام، آخرین پیام‌های همان ریشه را به‌عنوان بستر کوتاه اضافه کن
    for item in result:
        members = thread_members.get(item.thread_id, [])
        idx = next((i for i, m in enumerate(members) if m["id"] == item.message_id), -1)
        window = members[max(0, idx - recent_per_thread) : idx]
        item.thread_recent = [m for m in window if m["id"] != item.message_id]
    return result


def context_block(msg: ConversationMessage, max_chars: int = 1800) -> str:
    """متن ناشناس‌سازی‌شدهٔ پیام + زنجیرهٔ مکالمه، آماده برای مدل."""
    lines: list[str] = []
    if msg.ancestors:
        lines.append("[# بستر مکالمه (پاسخ به)], از قدیمی‌ترین به تازه‌ترین:]")
        for anc in reversed(msg.ancestors):
            lines.append(f"  [{anc['date']} | {anc['sender']} | پیام {anc['id']}]: {anc['text'][:320]}")
    if msg.thread_recent:
        lines.append("[# پیام‌های نزدیک همان بحث:]")
        for rec in msg.thread_recent[-2:]:
            lines.append(f"  [{rec['date']} | {rec['sender']}]: {rec['text'][:200]}")
    lines.append(f"[# پیام فعلی | {msg.date} | {msg.sender} | پیام {msg.message_id}]: {msg.text[:900]}")
    return "\n".join(lines)[:max_chars]
