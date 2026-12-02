"""Small, bounded Telegram history pages for SIWC context gathering."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from typing import Any


def source_link(peer_id: int, message_id: int, entity: Any | None = None) -> str | None:
    username = str(getattr(entity, "username", "") or "").strip().lstrip("@")
    if username:
        return f"https://t.me/{username}/{int(message_id)}"
    raw_peer = str(abs(int(peer_id)))
    if raw_peer.startswith("100"):
        return f"https://t.me/c/{raw_peer[3:]}/{int(message_id)}"
    return None


async def read_history_page(client: Any, entity: Any, group_id: int, *, days: int,
                            limit: int, before_message_id: int = 0) -> dict[str, Any]:
    """Read one newest-first Telegram page and return chronological, deduplicated context."""
    days = max(1, min(int(days), 30))
    limit = max(1, min(int(limit), 100))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    messages: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    overflow_cursor: int | None = None
    scanned = 0
    last_scanned_id: int | None = None
    page_filled = False
    async for message in client.iter_messages(
        entity, limit=min(limit * 3, 300), max_id=before_message_id or 0,
    ):
        scanned += 1
        last_scanned_id = int(message.id)
        date = message.date
        if date and date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        if date and date < cutoff:
            break
        if bool(getattr(message, "out", False)):
            continue
        message_id = int(message.id)
        key = (int(group_id), message_id)
        if key in seen:
            continue
        seen.add(key)
        reply_to = getattr(message, "reply_to", None)
        item = {
            "message_id": message_id,
            "sender_id": int(message.sender_id) if getattr(message, "sender_id", None) is not None else None,
            "date": date.isoformat() if date else None,
            "reply_to_message_id": int(getattr(reply_to, "reply_to_msg_id", 0) or 0) or None,
            "source_link": source_link(group_id, message_id, entity),
            "text": (message.message or "[сообщение без текста]").strip()[:360],
        }
        probe = messages + [item]
        encoded = json.dumps({"chat_id": group_id, "days": days, "messages": probe},
                             ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(encoded) > 38 * 1024 and messages:
            # This message is the next older one. The exclusive cursor leaves it
            # for the following page without repeating the already returned IDs.
            overflow_cursor = message_id + 1
            break
        if len(encoded) > 38 * 1024:
            item["text"] = item["text"][:100]
        messages.append(item)
        if len(messages) >= limit:
            page_filled = True
            break
    messages.reverse()
    oldest_date = datetime.fromisoformat(messages[0]["date"]) if messages and messages[0].get("date") else None
    scan_limit = min(limit * 3, 300)
    has_more = bool(overflow_cursor is not None or page_filled or scanned >= scan_limit)
    next_cursor = overflow_cursor
    if next_cursor is None and has_more:
        next_cursor = int(messages[0]["message_id"]) if page_filled and messages else last_scanned_id
    return {
        "chat_id": int(group_id), "days": days, "messages": messages,
        "has_more": has_more,
        "next_before_message_id": next_cursor,
    }
