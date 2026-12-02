from __future__ import annotations

import unittest
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from src.services.agent.history import read_history_page


class FakeTelegramClient:
    def __init__(self, messages):
        self.messages = messages
        self.calls = []

    async def iter_messages(self, entity, *, limit, max_id=0):
        self.calls.append({"limit": limit, "max_id": max_id})
        emitted = 0
        for message in sorted(self.messages, key=lambda item: item.id, reverse=True):
            if max_id and message.id >= max_id:
                continue
            yield message
            emitted += 1
            if emitted >= limit:
                break


def make_message(message_id: int, date: datetime, *, out: bool = False):
    return SimpleNamespace(
        id=message_id, date=date, out=out, sender_id=message_id + 100,
        message=f"сообщение {message_id}", reply_to=None,
    )


class AgentHistoryTests(unittest.IsolatedAsyncioTestCase):
    async def test_history_pages_preserve_order_and_exclusive_cursor(self):
        now = datetime.now(timezone.utc)
        client = FakeTelegramClient([make_message(i, now - timedelta(minutes=10 - i)) for i in range(1, 8)])
        entity = SimpleNamespace(username="example_group")
        first = await read_history_page(client, entity, -100123, limit=3, days=7)
        second = await read_history_page(
            client, entity, -100123, limit=3, days=7,
            before_message_id=first["next_before_message_id"],
        )

        self.assertEqual([item["message_id"] for item in first["messages"]], [5, 6, 7])
        self.assertTrue(first["has_more"])
        self.assertEqual(first["next_before_message_id"], 5)
        self.assertEqual([item["message_id"] for item in second["messages"]], [2, 3, 4])
        self.assertTrue(second["has_more"])
        self.assertEqual(client.calls, [{"limit": 9, "max_id": 0}, {"limit": 9, "max_id": 5}])
        self.assertTrue(all(item["source_link"].startswith("https://t.me/example_group/") for item in first["messages"]))

    async def test_history_stops_at_requested_time_window(self):
        now = datetime.now(timezone.utc)
        client = FakeTelegramClient([
            make_message(3, now - timedelta(hours=2)),
            make_message(2, now - timedelta(hours=25)),
            make_message(1, now - timedelta(days=3)),
        ])
        result = await read_history_page(client, SimpleNamespace(), -100123, limit=50, days=1)
        self.assertEqual([item["message_id"] for item in result["messages"]], [3])
        self.assertFalse(result["has_more"])
        self.assertIsNone(result["next_before_message_id"])

    async def test_filtered_messages_still_produce_a_cursor_when_scan_page_fills(self):
        now = datetime.now(timezone.utc)
        client = FakeTelegramClient([make_message(i, now, out=True) for i in range(1, 10)])
        result = await read_history_page(client, SimpleNamespace(), -100123, limit=3, days=7)
        self.assertEqual(result["messages"], [])
        self.assertTrue(result["has_more"])
        self.assertEqual(result["next_before_message_id"], 1)

    async def test_large_unicode_pages_stay_bounded_and_cursor_does_not_skip_the_overflow_message(self):
        now = datetime.now(timezone.utc)
        messages = [make_message(i, now - timedelta(minutes=200 - i)) for i in range(1, 201)]
        for item in messages:
            item.message = "💬" * 360
        client = FakeTelegramClient(messages)
        entity = SimpleNamespace()
        first = await read_history_page(client, entity, -100123, limit=100, days=7)
        second = await read_history_page(
            client, entity, -100123, limit=100, days=7,
            before_message_id=first["next_before_message_id"],
        )
        self.assertLess(len(json.dumps(first, ensure_ascii=False).encode("utf-8")), 48 * 1024)
        first_ids = {item["message_id"] for item in first["messages"]}
        second_ids = {item["message_id"] for item in second["messages"]}
        self.assertTrue(first["has_more"])
        self.assertTrue(second["has_more"] or second_ids)
        self.assertFalse(first_ids & second_ids)
        self.assertEqual(max(second_ids), min(first_ids) - 1)


if __name__ == "__main__":
    unittest.main()
