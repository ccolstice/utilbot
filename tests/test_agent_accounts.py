from __future__ import annotations

import base64
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.services.agent.session_store import AgentSessionStore


class AgentAccountsTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "accounts.sqlite3"
        conn = sqlite3.connect(self.path)
        conn.executescript("""
          CREATE TABLE agent_settings (key TEXT PRIMARY KEY, value TEXT, updated_at REAL);
          CREATE TABLE agent_account_settings (owner_user_id INTEGER, account_user_id INTEGER, key TEXT, value TEXT, updated_at REAL, PRIMARY KEY(owner_user_id,account_user_id,key));
          CREATE TABLE agent_telegram_sessions (
            owner_user_id INTEGER PRIMARY KEY, telegram_user_id INTEGER NOT NULL,
            telegram_username TEXT, encrypted_session TEXT NOT NULL, updated_at REAL NOT NULL
          );
          CREATE TABLE agent_telegram_accounts (
            owner_user_id INTEGER NOT NULL, telegram_user_id INTEGER NOT NULL,
            telegram_username TEXT, first_name TEXT, encrypted_session TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL, updated_at REAL NOT NULL,
            PRIMARY KEY(owner_user_id, telegram_user_id)
          );
          CREATE TABLE agent_account_features (
            owner_user_id INTEGER NOT NULL, feature TEXT NOT NULL,
            telegram_user_id INTEGER NOT NULL, updated_at REAL NOT NULL,
            PRIMARY KEY(owner_user_id, feature)
          );
        """)
        conn.commit()
        conn.close()
        self.connection_patch = patch(
            "src.services.agent.session_store.get_connection", side_effect=self._connect,
        )
        self.connection_patch.start()
        key = base64.urlsafe_b64encode(b"k" * 32).decode("ascii")
        self.store = AgentSessionStore(key)

    def tearDown(self):
        self.connection_patch.stop()
        self.temp_dir.cleanup()

    def _connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def test_primary_and_linked_accounts_store_encrypted_sessions_and_feature_mapping(self):
        self.store.save_session(7, 7, "owner", "primary-session-secret")
        self.store.save_linked_account(7, 8, "second", "Second", "linked-session-secret")

        accounts = AgentSessionStore.list_telegram_accounts(7)
        self.assertEqual([int(row["telegram_user_id"]) for row in accounts], [7, 8])
        conn = self._connect()
        try:
            stored = conn.execute(
                "SELECT encrypted_session FROM agent_telegram_accounts WHERE telegram_user_id=8",
            ).fetchone()[0]
        finally:
            conn.close()
        self.assertNotIn("linked-session-secret", stored)
        self.assertEqual(AgentSessionStore.account_for_feature(7, "reactions"), 7)

        AgentSessionStore.set_account_feature(7, "reactions", 8)
        self.assertEqual(AgentSessionStore.account_for_feature(7, "reactions"), 8)
        AgentSessionStore.set_account_feature(7, "reactions", 7)
        self.assertEqual(AgentSessionStore.account_for_feature(7, "reactions"), 7)

    def test_disabling_linked_account_removes_assignments_and_falls_back_to_primary(self):
        self.store.save_session(7, 7, "owner", "primary")
        self.store.save_linked_account(7, 8, "second", "Second", "linked")
        AgentSessionStore.set_account_feature(7, "archive", 8)

        self.assertTrue(AgentSessionStore.set_linked_account_enabled(7, 8, False))
        self.assertEqual(AgentSessionStore.account_for_feature(7, "archive"), 7)
        self.assertIsNone(self.store.load_linked_session(7, 8))
        self.assertEqual(self.store.load_linked_session(7, 8, include_disabled=True), "linked")

    def test_ten_account_limit_includes_the_primary_account(self):
        self.store.save_session(7, 7, "owner", "primary")
        for account_id in range(8, 17):
            self.store.save_linked_account(7, account_id, None, None, f"session-{account_id}")
        with self.assertRaisesRegex(ValueError, "не больше 10"):
            self.store.save_linked_account(7, 17, None, None, "overflow")
        self.assertEqual(len(AgentSessionStore.list_telegram_accounts(7)), 10)


if __name__ == "__main__":
    unittest.main()
