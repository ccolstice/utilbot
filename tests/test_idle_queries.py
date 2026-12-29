"""Synthetic SQLite tests. VM steps detect scans, not actual Turso billing."""
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from src.db import database
from src.services import reminder_service as reminders
from src.services.agent import session_store as sessions

Store = sessions.AgentSessionStore


class IdleQueries(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        backend = patch.multiple(database, DATABASE_BACKEND="sqlite", DATABASE_FILE=Path(tmp.name) / "fixture.db")
        backend.start()
        self.addCleanup(backend.stop)
        database.init_db()
        self.db = database.get_connection()
        self.addCleanup(self.db.close)

    def test_idle_cost_does_not_scale_with_history(self):
        self.db.executemany(
            "INSERT INTO agent_account_inbox(account_user_id,peer_id,message_id,received_at) VALUES (7,8,?,100)",
            ((i,) for i in range(5000)))
        self.db.executemany(
            "INSERT INTO reminders(user_id,title,due_at,status) VALUES (7,?,'2020-01-01','done')",
            ((str(i),) for i in range(5000)))
        self.db.commit()
        steps = []

        def connect():
            conn = database.get_connection()
            conn.set_progress_handler(lambda: steps.append(1), 100)
            return conn

        with patch.object(sessions, "get_connection", connect), patch.object(reminders, "get_connection", connect):
            for poll in (Store.claim_analysis_batch, Store.pending_reaction_messages):
                steps.clear()
                self.assertEqual(poll(7, account_user_id=7), [])
                self.assertLess(len(steps), 30, poll.__name__)
            steps.clear()
            self.assertEqual(reminders._reminder_schedule(), ([], 300.0))
            self.assertLess(len(steps), 30)

    def test_analysis_recovery_and_budget(self):
        self.db.execute("""INSERT INTO agent_account_groups
            (owner_user_id,account_user_id,peer_id,title,monitor_enabled,auto_analysis,updated_at)
            VALUES (7,7,8,'fixture',1,1,1)""")
        today = datetime.now(timezone.utc).strftime("budget:%Y%m%d")
        self.db.executemany("""INSERT INTO agent_account_inbox
            (account_user_id,peer_id,message_id,received_at,analysis_status,analysis_reason)
            VALUES (?,8,?,?,?,?)""",
            [(7,1,1,"processing",None),(7,2,2,"deferred","budget:20000101"),
             (7,3,3,"deferred",today),(7,4,4,"queued",None),(9,5,5,"queued",None)])
        self.db.commit()
        self.assertEqual(Store.claim_analysis_batch(7, account_user_id=7), [(8,1),(8,2),(8,4)])
        self.assertEqual(Store.claim_analysis_batch(7, account_user_id=7), [])

    def test_reactions_due_and_stale(self):
        self.db.execute("""INSERT INTO agent_account_groups
            (owner_user_id,account_user_id,peer_id,title,monitor_enabled,auto_reactions,updated_at)
            VALUES (7,7,8,'fixture',1,1,1)""")
        self.db.execute("INSERT INTO agent_account_settings VALUES (7,7,'agent_reaction_owner_enabled','1',1)")
        self.db.executemany("""INSERT INTO agent_account_inbox
            (account_user_id,peer_id,message_id,sender_id,received_at,reaction_status,reaction_next_at)
            VALUES (7,8,?,7,1,?,?)""",
            [(1,"queued",None),(2,"queued",1),(3,"queued",9999999999),(4,"sending",None)])
        self.db.commit()
        rows = Store.pending_reaction_messages(7, account_user_id=7)
        self.assertEqual([x[1] for x in rows], [1,2])
        self.assertEqual(Store.pending_reaction_messages(7, account_user_id=7), [])
        self.assertEqual(self.db.execute("SELECT reaction_status FROM agent_account_inbox WHERE message_id=1")
                         .fetchone()[0], "sending")
        self.assertEqual(self.db.execute("SELECT reaction_status FROM agent_account_inbox WHERE message_id=4")
                         .fetchone()[0], "uncertain")

    def test_concurrent_migration_only_accepts_verified_duplicate(self):
        with patch.object(database, "_column_exists", side_effect=[False, True]):
            database._ensure_column(self.db, "agent_account_inbox", "analysis_started_at REAL")
        with patch.object(database, "_column_exists", side_effect=[False, False]):
            with self.assertRaisesRegex(Exception, "duplicate column name"):
                database._ensure_column(self.db, "agent_account_inbox", "analysis_started_at REAL")

    def test_upgrade_preserves_inbox_and_is_repeatable(self):
        for name in ("analysis_started_at", "reaction_started_at"):
            self.db.execute("ALTER TABLE agent_account_inbox DROP COLUMN " + name)
        self.db.execute("""INSERT INTO agent_account_inbox
            (account_user_id,peer_id,message_id,received_at) VALUES (7,8,1,1)""")
        self.db.commit()
        database.init_db()
        database.init_db()
        row = self.db.execute("SELECT message_id,analysis_started_at,reaction_started_at FROM agent_account_inbox").fetchone()
        self.assertEqual(tuple(row), (1, None, None))

    def test_reminder_deadlines(self):
        self.db.executemany("""INSERT INTO reminders(user_id,title,due_at,next_retry_at)
            VALUES (7,?,?,?)""", [("later","2020-01-01","2099-01-01"),("retry","2020-01-02","2020-01-03"),
                                   ("future","2099-01-01","2020-01-01"),("first","2020-01-01",None)])
        self.db.commit()
        rows, delay = reminders._reminder_schedule()
        self.assertEqual(delay, 0)
        self.assertEqual([x["title"] for x in rows], ["first", "retry"])
