from __future__ import annotations

import os
import sqlite3
import sys
import types
import unittest
from unittest.mock import patch

from src.db import database


class PersistentSqliteConnection:
    def __init__(self, connection):
        self.connection = connection

    def execute(self, sql, parameters=()):
        return self.connection.execute(sql, parameters)

    def executescript(self, script):
        return self.connection.executescript(script)

    def commit(self):
        self.connection.commit()

    def rollback(self):
        self.connection.rollback()

    def close(self):
        # Keep this in-memory stand-in alive across get_connection calls.
        pass


class TursoBackendTests(unittest.TestCase):
    def test_turso_backend_uses_remote_connector_and_initializes_agent_search_schema(self):
        connection = sqlite3.connect(":memory:")
        calls = []
        driver = types.ModuleType("turso_serverless")

        def connect(url, *, auth_token):
            calls.append((url, auth_token))
            return PersistentSqliteConnection(connection)

        driver.connect = connect
        with patch.object(database, "DATABASE_BACKEND", "turso"), \
             patch.dict(os.environ, {
                 "TURSO_DATABASE_URL": "libsql://unit-test.turso.io",
                 "TURSO_AUTH_TOKEN": "unit-test-token",
             }), patch.dict(sys.modules, {"turso_serverless": driver}):
            database.init_db()
            conn = database.get_connection()
            try:
                columns = {row["name"] for row in conn.execute("PRAGMA table_info(agent_archive_refs)").fetchall()}
            finally:
                conn.close()

        self.assertEqual(calls, [
            ("libsql://unit-test.turso.io", "unit-test-token"),
            ("libsql://unit-test.turso.io", "unit-test-token"),
        ])
        self.assertIn("search_text_folded", columns)
        self.assertIn("search_text", columns)

    def test_turso_backend_refuses_to_fall_back_without_credentials(self):
        with patch.object(database, "DATABASE_BACKEND", "turso"), \
             patch.dict(os.environ, {"TURSO_DATABASE_URL": "", "TURSO_AUTH_TOKEN": ""}):
            with self.assertRaisesRegex(RuntimeError, "refusing local fallback"):
                database.get_connection()


if __name__ == "__main__":
    unittest.main()
