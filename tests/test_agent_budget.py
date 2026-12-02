from __future__ import annotations

import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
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
            side_effect=self._connect,
        )
        self.connection_patch.start()

    def tearDown(self):
        self.connection_patch.stop()
        self.temp_dir.cleanup()

    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        return conn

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

    def test_simultaneous_reservations_do_not_exceed_daily_category_limits(self):
        now = 50 * 86400 + 1000
        kinds = ["automatic"] * 35 + ["manual"] * 20
        barrier = threading.Barrier(len(kinds))

        def reserve(kind):
            barrier.wait(timeout=10)
            return kind, AgentRequestBudget.reserve(42, kind, now=now)

        with patch.object(AgentRequestBudget, "HOURLY_TOTAL", 100):
            with ThreadPoolExecutor(max_workers=len(kinds)) as pool:
                results = list(pool.map(reserve, kinds))
        accepted = {kind: sum(1 for result_kind, ok in results if result_kind == kind and ok)
                    for kind in {"automatic", "manual"}}
        self.assertEqual(accepted, {"automatic": 20, "manual": 10})

    def test_simultaneous_reservations_do_not_exceed_shared_hourly_limit(self):
        now = 51 * 86400 + 1000
        barrier = threading.Barrier(30)

        def reserve(index):
            barrier.wait(timeout=10)
            kind = "automatic" if index % 2 else "manual"
            return AgentRequestBudget.reserve(43, kind, now=now)

        with patch.object(AgentRequestBudget, "DAILY_AUTOMATIC", 30), \
             patch.object(AgentRequestBudget, "DAILY_MANUAL", 30):
            with ThreadPoolExecutor(max_workers=30) as pool:
                results = list(pool.map(reserve, range(30)))
        self.assertEqual(sum(results), AgentRequestBudget.HOURLY_TOTAL)

    def test_budget_reset_time_matches_hourly_or_daily_exhaustion(self):
        now = 60 * 86400 + 20_000
        for index in range(5):
            self.assertTrue(AgentRequestBudget.reserve(44, "manual", now=now))
        self.assertEqual(AgentRequestBudget.next_available_at(44, "manual", now=now), now + 3600)

        day_now = 61 * 86400 + 20_000
        for timestamp in (day_now - 10_000, day_now - 5_000):
            self.assertTrue(AgentRequestBudget.reserve(45, "manual", now=timestamp))
        with patch.object(AgentRequestBudget, "DAILY_MANUAL", 2):
            self.assertEqual(
                AgentRequestBudget.next_available_at(45, "manual", now=day_now),
                (day_now // 86400 + 1) * 86400,
            )


if __name__ == "__main__":
    unittest.main()
