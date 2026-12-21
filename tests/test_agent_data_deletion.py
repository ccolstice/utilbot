from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.services.agent.archive_store import AgentArchiveStore
from src.services.agent.memory_store import AgentMemoryStore
from src.services.agent.session_store import AgentSessionStore


class AgentDataDeletionTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "agent.sqlite3"
        conn = sqlite3.connect(self.path)
        conn.executescript("""
          CREATE TABLE agent_archive_refs (source_peer_id INTEGER, source_message_id INTEGER,
            archive_chat_id INTEGER, archive_message_id INTEGER, copy_status TEXT,
            search_text TEXT, search_text_folded TEXT, source_date TEXT, media_status TEXT,
            created_at REAL DEFAULT 0, updated_at REAL DEFAULT 0);
          CREATE TABLE agent_memory_refs (scope_type TEXT, scope_key TEXT, archive_chat_id INTEGER,
            archive_message_id INTEGER);
          CREATE TABLE agent_account_inbox (account_user_id INTEGER DEFAULT 7, peer_id INTEGER, message_id INTEGER);
          CREATE TABLE agent_account_groups (owner_user_id INTEGER, account_user_id INTEGER, peer_id INTEGER, title TEXT, updated_at REAL);
          CREATE TABLE agent_account_settings (owner_user_id INTEGER);
          CREATE TABLE agent_action_circuit_breakers (owner_user_id INTEGER, account_user_id INTEGER, peer_id INTEGER);
          INSERT INTO agent_account_groups VALUES (7,7,1001,'Группа 1',1),(7,7,1002,'Группа 2',1);
          CREATE TABLE agent_digests (owner_user_id INTEGER, peer_id INTEGER);
          CREATE TABLE agent_tasks (owner_user_id INTEGER, task_type TEXT, scope_peer_id INTEGER,
            status TEXT, lease_until REAL, lease_token TEXT, updated_at REAL);
          CREATE TABLE agent_actions (owner_user_id INTEGER, source_peer_id INTEGER);
          CREATE TABLE agent_selected_chats (owner_user_id INTEGER, chat_id INTEGER, title TEXT);
          CREATE TABLE agent_groups (owner_user_id INTEGER, peer_id INTEGER);
          CREATE TABLE agent_archive_config (owner_user_id INTEGER);
          CREATE TABLE agent_ai_requests (owner_user_id INTEGER);
          CREATE TABLE agent_telegram_sessions (owner_user_id INTEGER, telegram_user_id INTEGER);
          CREATE TABLE agent_telegram_accounts (owner_user_id INTEGER, telegram_user_id INTEGER);
          CREATE TABLE agent_account_features (owner_user_id INTEGER, feature TEXT, telegram_user_id INTEGER);
          CREATE TABLE agent_settings (key TEXT PRIMARY KEY, value TEXT, updated_at REAL);
          CREATE TABLE agent_worker_state (worker_name TEXT);
          INSERT INTO agent_archive_refs (source_peer_id, source_message_id, archive_chat_id,
            archive_message_id, copy_status) VALUES (1001, 10, 9001, 101, 'copied');
          INSERT INTO agent_archive_refs (source_peer_id, source_message_id, archive_chat_id,
            archive_message_id, copy_status) VALUES (1001, 11, 9001, 102, 'uncertain');
          INSERT INTO agent_archive_refs (source_peer_id, source_message_id, archive_chat_id,
            archive_message_id, copy_status) VALUES (1002, 12, 9001, 103, 'copied');
          INSERT INTO agent_memory_refs VALUES ('group', '1001', 9001, 201);
          INSERT INTO agent_memory_refs VALUES ('topic', '1001:topic', 9001, 202);
          INSERT INTO agent_memory_refs VALUES ('topic', '10010:topic', 9001, 203);
          INSERT INTO agent_account_inbox VALUES (7,1001, 10);
          INSERT INTO agent_account_inbox VALUES (7,1002, 12);
          INSERT INTO agent_digests VALUES (7, 1001);
          INSERT INTO agent_digests VALUES (7, 1002);
          INSERT INTO agent_tasks VALUES (7, 'archive_backfill', 1001, 'queued', NULL, NULL, 0);
          INSERT INTO agent_tasks VALUES (7, 'manual_question', NULL, 'completed', NULL, NULL, 0);
          INSERT INTO agent_actions VALUES (7, 1001);
          INSERT INTO agent_selected_chats VALUES (7, 1001, 'Группа 1');
          INSERT INTO agent_selected_chats VALUES (7, 1002, 'Группа 2');
          INSERT INTO agent_groups VALUES (7, 1001);
          INSERT INTO agent_archive_config VALUES (7);
          INSERT INTO agent_ai_requests VALUES (7);
          INSERT INTO agent_telegram_sessions VALUES (7,7);
          INSERT INTO agent_settings VALUES ('agent_owner_interests', 'x', 0);
          INSERT INTO agent_settings VALUES ('unrelated', 'y', 0);
          INSERT INTO agent_worker_state VALUES ('agent_monitor');
          INSERT INTO agent_worker_state VALUES ('other_worker');
        """)
        conn.commit()
        conn.close()
        self.patch = patch(
            "src.services.agent.archive_store.get_connection", side_effect=self._connect,
        )
        self.patch.start()
        self.memory_patch = patch(
            "src.services.agent.memory_store.get_connection", side_effect=self._connect,
        )
        self.memory_patch.start()
        self.session_patch = patch(
            "src.services.agent.session_store.get_connection", side_effect=self._connect,
        )
        self.session_patch.start()

    def _connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def tearDown(self):
        self.session_patch.stop()
        self.memory_patch.stop()
        self.patch.stop()
        self.temp_dir.cleanup()

    def test_archive_cleanup_selects_only_confirmed_private_copies(self):
        self.assertEqual(AgentArchiveStore.archive_message_ids(1001), {9001: [101]})
        self.assertEqual(AgentArchiveStore.unresolved_copy_count(1001), 1)
        self.assertEqual(AgentArchiveStore.unresolved_copy_count(), 1)
        # These are archive message IDs (101), never source group IDs (10).
        self.assertNotIn(10, AgentArchiveStore.archive_message_ids(1001)[9001])
        AgentArchiveStore.delete_source_refs(1001)
        conn = self._connect()
        try:
            remaining = conn.execute("SELECT source_peer_id FROM agent_archive_refs").fetchall()
        finally:
            conn.close()
        self.assertEqual([int(row[0]) for row in remaining], [1002])

    def test_archive_index_is_casefolded_bounded_and_scoped_to_selected_chats(self):
        conn = self._connect()
        try:
            conn.execute(
                "UPDATE agent_archive_refs SET search_text=?, search_text_folded=?, source_date=? "
                "WHERE source_peer_id=1001 AND source_message_id=10",
                ("Общий запрос: спасибо, бро, это оч мили", "общий запрос: спасибо, бро, это оч мили", "2026-10-01T00:00:00+00:00"),
            )
            conn.execute(
                "UPDATE agent_archive_refs SET search_text=?, search_text_folded=? "
                "WHERE source_peer_id=1002 AND source_message_id=12",
                ("Общий запрос: LocalSend передача файлов", "общий запрос: localsend передача файлов"),
            )
            conn.execute(
                "INSERT INTO agent_archive_refs (source_peer_id, source_message_id, archive_chat_id, "
                "archive_message_id, copy_status, search_text, search_text_folded) "
                "VALUES (1003, 13, 9001, 104, 'copied', 'общий запрос чужая группа', 'общий запрос чужая группа')",
            )
            conn.commit()
        finally:
            conn.close()
        self.assertEqual(AgentArchiveStore.search_index(7, "МИЛИ", 1)[0]["source_message_id"], 10)
        self.assertEqual(AgentArchiveStore.search_index(7, "localsend", 5)[0]["source_peer_id"], 1002)
        self.assertEqual(AgentArchiveStore.search_index(7, "передача LocalSend", 5)[0]["source_peer_id"], 1002)
        self.assertEqual(AgentArchiveStore.search_index(7, '"localsend передача"', 5)[0]["source_peer_id"], 1002)
        self.assertEqual(AgentArchiveStore.search_index(7, '"передача LocalSend"', 5), [])
        first = AgentArchiveStore.search_index(7, "общий запрос", 1, 0)
        second = AgentArchiveStore.search_index(7, "общий запрос", 1, 1)
        self.assertEqual(len(first), 1)
        self.assertEqual(len(second), 1)
        self.assertNotEqual(first[0]["source_message_id"], second[0]["source_message_id"])
        self.assertEqual(len(AgentArchiveStore.search_index(7, "общий запрос", 20)), 2)
        self.assertEqual(AgentArchiveStore.search_index(7, "нет такого", 5), [])
        self.assertEqual(AgentArchiveStore.unindexed_copy_count(7), 0)

    def test_group_cleanup_removes_only_that_groups_memory_and_agent_records(self):
        self.assertEqual(AgentMemoryStore.archive_message_ids(1001), {9001: [201, 202]})
        AgentMemoryStore.delete_refs(1001)
        AgentSessionStore.clear_group_data(7, 1001)
        conn = self._connect()
        try:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM agent_account_inbox WHERE peer_id=1001").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM agent_digests WHERE peer_id=1001").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM agent_tasks WHERE task_type='archive_backfill'").fetchone()[0], 0)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM agent_selected_chats").fetchone()[0], 2)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM agent_memory_refs").fetchone()[0], 1)
        finally:
            conn.close()

    def test_full_clear_removes_agent_data_and_leaves_emergency_stop_enabled(self):
        AgentSessionStore.clear_all_agent_data(7)
        conn = self._connect()
        try:
            for table in ("agent_archive_refs", "agent_memory_refs", "agent_account_inbox", "agent_tasks",
                          "agent_actions", "agent_selected_chats", "agent_groups", "agent_ai_requests",
                          "agent_telegram_sessions", "agent_telegram_accounts", "agent_account_features"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0], 0, table)
            self.assertEqual(conn.execute("SELECT value FROM agent_settings WHERE key='agent_emergency_stop'").fetchone()[0], "1")
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM agent_settings WHERE key='unrelated'").fetchone()[0], 1)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM agent_worker_state WHERE worker_name='other_worker'").fetchone()[0], 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
