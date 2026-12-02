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
            "status TEXT NOT NULL, updated_at REAL NOT NULL)"
        )
        conn.execute(
            "INSERT INTO agent_tasks VALUES (?, ?, 'processing', 0)",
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


if __name__ == "__main__":
    unittest.main()
