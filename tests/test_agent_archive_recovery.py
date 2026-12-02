from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.services.agent.archive_store import AgentArchiveStore


class AgentArchiveRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "archive.sqlite3"
        conn = sqlite3.connect(self.path)
        conn.execute("""CREATE TABLE agent_archive_refs (
            source_peer_id INTEGER NOT NULL, source_message_id INTEGER NOT NULL,
            archive_chat_id INTEGER NOT NULL, archive_message_id INTEGER,
            media_status TEXT NOT NULL DEFAULT 'pending', copy_status TEXT NOT NULL DEFAULT 'pending',
            search_text TEXT, search_text_folded TEXT, source_date TEXT,
            created_at REAL NOT NULL, updated_at REAL NOT NULL,
            PRIMARY KEY(source_peer_id, source_message_id))""")
        conn.commit()
        conn.close()
        self.connection_patch = patch(
            "src.services.agent.archive_store.get_connection", side_effect=self._connect,
        )
        self.connection_patch.start()

    def _connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def tearDown(self):
        self.connection_patch.stop()
        self.temp_dir.cleanup()

    def test_reservation_and_uncertain_copy_survive_restart_without_blind_resend(self):
        self.assertEqual(AgentArchiveStore.reserve_copy(1001, 81, 9001), "reserved")
        # A crash after reservation leaves 'sending'; a restart must reconcile,
        # not receive a second reservation that authorizes another Telegram send.
        self.assertEqual(AgentArchiveStore.reserve_copy(1001, 81, 9001), "sending")
        AgentArchiveStore.set_copy_status(1001, 81, "uncertain")
        self.assertEqual(AgentArchiveStore.reserve_copy(1001, 81, 9001), "uncertain")
        self.assertEqual(AgentArchiveStore.unresolved_copy_count(1001), 1)

        # Simulate finding the unique marker after the request may have reached Telegram.
        AgentArchiveStore.set_copy_status(
            1001, 81, "copied", archive_message_id=7001,
            search_text="Скрин с подписью", source_date="2026-11-01T00:00:00+00:00",
        )
        self.assertEqual(AgentArchiveStore.reserve_copy(1001, 81, 9001), "copied")
        self.assertEqual(AgentArchiveStore.archive_message_ids(1001), {9001: [7001]})
        self.assertEqual(AgentArchiveStore.unresolved_copy_count(), 0)


if __name__ == "__main__":
    unittest.main()
