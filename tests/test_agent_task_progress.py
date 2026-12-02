from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from src.services.agent.task_store import AgentTaskStore


class AgentTaskProgressTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.path = Path(self.temp_dir.name) / "tasks.sqlite3"
        conn = sqlite3.connect(self.path)
        conn.execute(
            "CREATE TABLE agent_tasks (id TEXT PRIMARY KEY, metadata_json TEXT NOT NULL, "
            "status TEXT NOT NULL, updated_at REAL NOT NULL, next_attempt_at REAL NOT NULL DEFAULT 0, "
            "lease_until REAL, lease_token TEXT, last_error TEXT)"
        )
        conn.execute(
            "INSERT INTO agent_tasks (id, metadata_json, status, updated_at) VALUES (?, ?, 'processing', 0)",
            ("task-1", json.dumps({"days": 7, "limit": 500})),
        )
        conn.commit()
        conn.close()
        self.connection_patch = patch(
            "src.services.agent.task_store.get_connection",
            side_effect=self._connect,
        )
        self.connection_patch.start()

    def _connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    def tearDown(self):
        self.connection_patch.stop()
        self.temp_dir.cleanup()

    def test_backfill_cursor_and_counters_survive_a_worker_retry(self):
        counts = {"copied": 123, "skipped": 4, "uncertain": 1, "missing": 2, "total": 130}
        self.assertTrue(AgentTaskStore.update_task_progress(
            "task-1", cursor_message_id=987, scanned=140, counts=counts,
        ))
        metadata = AgentTaskStore.get_task_metadata("task-1")
        self.assertEqual(metadata["days"], 7)
        self.assertEqual(metadata["limit"], 500)
        self.assertEqual(metadata["cursor_message_id"], 987)
        self.assertEqual(metadata["scanned"], 140)
        self.assertEqual(metadata["counts"], counts)

    def test_uncertain_archive_item_is_persisted_separately_for_reconciliation(self):
        counts = {"copied": 2, "skipped": 0, "uncertain": 1, "missing": 0, "total": 3}
        self.assertTrue(AgentTaskStore.update_task_progress(
            "task-1", cursor_message_id=987, scanned=140, counts=counts,
            pending_message_id=991,
        ))
        metadata = AgentTaskStore.get_task_metadata("task-1")
        self.assertEqual(metadata["cursor_message_id"], 987)
        self.assertEqual(metadata["pending_message_id"], 991)
        self.assertEqual(metadata["counts"]["uncertain"], 1)

    def test_budget_deferral_returns_task_to_queue_without_consuming_attempt(self):
        conn = self._connect()
        try:
            conn.execute("UPDATE agent_tasks SET lease_token='lease-1' WHERE id='task-1'")
            conn.commit()
            self.assertTrue(AgentTaskStore.defer_until(conn, "task-1", "lease-1", 9999999999))
            row = conn.execute(
                "SELECT status, next_attempt_at, lease_token, last_error FROM agent_tasks WHERE id='task-1'",
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row["status"], "queued")
        self.assertEqual(row["next_attempt_at"], 9999999999)
        self.assertIsNone(row["lease_token"])
        self.assertEqual(row["last_error"], "budget_exhausted")


if __name__ == "__main__":
    unittest.main()
