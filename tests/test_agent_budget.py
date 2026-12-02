from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.services.agent.budget import AgentRequestBudget


class AgentRequestBudgetTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "budget.sqlite3"
        conn = sqlite3.connect(self.path)
        conn.execute(
            "CREATE TABLE agent_ai_requests (id INTEGER PRIMARY KEY AUTOINCREMENT, "
            "owner_user_id INTEGER NOT NULL, request_kind TEXT NOT NULL, created_at REAL NOT NULL)"
        )
        conn.close()
        self.connection_patch = patch(
            "src.services.agent.budget.get_connection",
            side_effect=lambda: sqlite3.connect(self.path),
        )
        self.connection_patch.start()

    def tearDown(self):
        self.connection_patch.stop()
        self.temp_dir.cleanup()

    def test_automatic_requests_cannot_consume_manual_daily_reserve(self):
        now = 20 * 86400 + 20_000
        for index in range(20):
            self.assertTrue(AgentRequestBudget.reserve(42, "automatic", now=now))
            if index % 5 == 4:
                now += 3601
        self.assertFalse(AgentRequestBudget.reserve(42, "automatic", now=now))
        for index in range(10):
            self.assertTrue(AgentRequestBudget.reserve(42, "manual", now=now))
            if index % 5 == 4:
                now += 3601
        self.assertFalse(AgentRequestBudget.reserve(42, "manual", now=now))

    def test_global_hourly_limit_is_shared_by_both_categories(self):
        now = 30 * 86400 + 1000
        self.assertTrue(AgentRequestBudget.reserve(42, "automatic", now=now))
        self.assertTrue(AgentRequestBudget.reserve(42, "manual", now=now + 1))
        self.assertTrue(AgentRequestBudget.reserve(42, "automatic", now=now + 2))
        self.assertTrue(AgentRequestBudget.reserve(42, "manual", now=now + 3))
        self.assertTrue(AgentRequestBudget.reserve(42, "automatic", now=now + 4))
        self.assertFalse(AgentRequestBudget.reserve(42, "manual", now=now + 5))
        self.assertTrue(AgentRequestBudget.reserve(42, "manual", now=now + 3601))


if __name__ == "__main__":
    unittest.main()
