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


def format_search_hit(group_id: int, message: Any, entity: Any) -> dict[str, Any]:
    """Return bounded source metadata for one Telegram search result."""
    date = getattr(message, "date", None)
    if date and date.tzinfo is None:
        date = date.replace(tzinfo=timezone.utc)
    message_id = int(message.id)
    return {
        "message_id": message_id,
        "sender_id": int(message.sender_id) if getattr(message, "sender_id", None) is not None else None,
        "date": date.isoformat() if date else None,
        "source_link": source_link(group_id, message_id, entity),
        # Telegram exposes media captions through message.message as well.
        "text": (getattr(message, "message", None) or "[сообщение без текста]").strip()[:500],
    }


async def read_history_page(client: Any, entity: Any, group_id: int, *, days: int,
                            limit: int, before_message_id: int = 0) -> dict[str, Any]:
    """Read one newest-first Telegram page and return chronological, deduplicated context."""
    days = max(1, min(int(days), 30))
    limit = max(1, min(int(limit), 100))
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    messages: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()
    scanned = 0
    last_scanned_id: int | None = None
    page_filled = False
    time_boundary_reached = False
    byte_overflow = False
    hit_scan_limit = False
    scan_limit = min(limit * 3, 300)
    async for message in client.iter_messages(
        entity, limit=scan_limit + 1, max_id=before_message_id or 0,
    ):
        if scanned >= scan_limit:
            hit_scan_limit = True
            break
        scanned += 1
        last_scanned_id = int(message.id)
        date = message.date
        if date and date.tzinfo is None:
            date = date.replace(tzinfo=timezone.utc)
        if date and date < cutoff:
            time_boundary_reached = True
            break
        if bool(getattr(message, "out", False)):
            continue
        if len(messages) >= limit:
            page_filled = True
            break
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
            # Cursor at the oldest included message. Telegram's max_id is
            # exclusive, so the older overflow item is included next time.
            byte_overflow = True
            break
        if len(encoded) > 38 * 1024:
            item["text"] = item["text"][:100]
        messages.append(item)
    messages.reverse()
    oldest_date = datetime.fromisoformat(messages[0]["date"]) if messages and messages[0].get("date") else None
    has_more = bool(not time_boundary_reached and (page_filled or hit_scan_limit or byte_overflow))
    next_cursor = None
    if has_more:
        next_cursor = int(messages[0]["message_id"]) if messages and (page_filled or byte_overflow) else last_scanned_id
        if before_message_id and next_cursor is not None and next_cursor >= before_message_id:
            # Never return a cursor that can cause an identical page loop.
            has_more = False
            next_cursor = None
    return {
        "chat_id": int(group_id), "days": days, "messages": messages,
        "has_more": has_more,
        "next_before_message_id": next_cursor,
    }
