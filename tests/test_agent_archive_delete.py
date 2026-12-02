from __future__ import annotations

import unittest

from src.services.agent.archive_delete import delete_archive_copies


class FakeTelegramClient:
    def __init__(self, fail_on_call: int | None = None):
        self.fail_on_call = fail_on_call
        self.deleted = []
        self.calls = 0

    async def get_entity(self, archive_chat_id):
        return {"archive_chat_id": archive_chat_id}

    async def delete_messages(self, entity, message_ids):
        self.calls += 1
        if self.calls == self.fail_on_call:
            raise RuntimeError("simulated Telegram API failure")
        self.deleted.extend((entity["archive_chat_id"], item) for item in message_ids)


class ArchiveDeleteTests(unittest.IsolatedAsyncioTestCase):
    async def test_partial_api_failure_propagates_and_retry_repeats_known_archive_ids(self):
        archive_ids = {9001: list(range(1000, 1101))}
        failing = FakeTelegramClient(fail_on_call=2)
        with self.assertRaisesRegex(RuntimeError, "simulated Telegram API failure"):
            await delete_archive_copies(failing, archive_ids)
        self.assertEqual(len(failing.deleted), 100)
        self.assertTrue(all(chat_id == 9001 for chat_id, _ in failing.deleted))

        retry = FakeTelegramClient()
        deleted = await delete_archive_copies(retry, archive_ids)
        self.assertEqual(deleted, 101)
        self.assertEqual({message_id for _, message_id in retry.deleted}, set(archive_ids[9001]))
        self.assertNotIn(10, {message_id for _, message_id in retry.deleted})

    async def test_deletion_deduplicates_archive_ids(self):
        client = FakeTelegramClient()
        deleted = await delete_archive_copies(client, {9001: [101, 101, -1, 0, 102]})
        self.assertEqual(deleted, 2)
        self.assertEqual(client.deleted, [(9001, 101), (9001, 102)])


if __name__ == "__main__":
    unittest.main()
