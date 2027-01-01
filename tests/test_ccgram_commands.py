"""Offline owner routing checks with the real SQLite schema and mock Telegram."""
import asyncio
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.db import database
from src.services.secretary_service import SecretaryService
from src.services.telethon_readonly_poc import TelethonReadonlyPoc


class CommandRouting(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        path = Path(tmp.name) / "fixture.db"
        backend = patch.multiple(database, DATABASE_BACKEND="sqlite", DATABASE_FILE=path)
        backend.start()
        self.addCleanup(backend.stop)
        database.init_db()
        self.conn = sqlite3.connect(path)
        self.addCleanup(self.conn.close)
        self.conn.row_factory = sqlite3.Row
        self.settings = SimpleNamespace(secretary_owner_user_id=7, secretary_bot_token="fixture",
                                        agent_session_encryption_key="")
        self.monitor = TelethonReadonlyPoc(self.settings)
        self.service = self.make_service()
        self.ops = []
        self.conn.set_trace_callback(self.ops.append)

    def make_service(self):
        service = SecretaryService(self.settings, ccgram_changed=self.monitor.set_ccgram_enabled)

        async def db(fn):
            with self.conn:
                return fn(self.conn)

        service._db = db
        service._api = AsyncMock()
        service._render_control_panel = AsyncMock()
        service._edit_or_send = AsyncMock()
        return service

    async def click(self, data, sender=7, chat=7, kind="private"):
        await self.service._callback({"callback_query": {
            "from": {"id": sender}, "data": "hist:" + data,
            "message": {"chat": {"id": chat, "type": kind}, "message_id": 45},
        }})

    async def test_owner_only_and_idempotent(self):
        for sender, chat, kind in [(8, 7, "private"), (7, -9, "group"), (7, 8, "private")]:
            await self.click("ccgram:on", sender, chat, kind)
        self.assertFalse(self.service.ccgram_enabled)
        await self.service._handle_dm({"from": {"id": 7}, "chat": {"type": "private", "id": 7},
                                      "text": "📱 c.c.gram", "message_id": 15})
        panel = self.service._render_control_panel.await_args.args
        self.assertIn("выключен", panel[1])
        self.assertNotIn("\\n", panel[1])
        self.assertEqual(panel[2][0][0]["callback_data"], "hist:ccgram:on")
        self.service.pending_quick_confirmation = {"command_text": ".hack"}
        await self.click("ccgram:on")
        self.assertIsNone(self.service.pending_quick_confirmation)
        self.ops.clear()
        await self.click("ccgram:on")
        self.assertTrue(self.service.ccgram_enabled)
        self.assertEqual(self.ops, [])
        await self.click("ccgram:off")
        self.assertFalse(self.service.ccgram_enabled)
        await self.service._execute(".flip abc", "test", 42, source={})
        self.service._edit_or_send.assert_awaited_once()

    async def test_restart_jobs_and_no_per_message_reads(self):
        self.conn.execute("INSERT INTO secretary_meta VALUES('last_update_id','41')")
        for kind in ("type", "delete", "spam", "typing", "mute"):
            await self.service._create_job(kind, "test", 42)
        await self.service._set_ccgram(True)
        fresh = self.make_service()
        jobs, offset = await fresh._load_startup_state()
        self.assertEqual(offset, 42)
        self.assertTrue(fresh.ccgram_enabled)
        self.assertEqual({job["kind"] for job in jobs}, {"type", "delete"})
        self.ops.clear()
        for cmd in "type flip tiny del mute unmute hack spam typing".split():
            await fresh._execute(f".{cmd} test", "test", 42, source={"message_id": 1})
        fresh._api.assert_not_awaited()
        fresh._edit_or_send.assert_not_awaited()
        self.assertEqual(self.ops, [])
        self.settings.secretary_owner_user_id = 8
        other = self.make_service()
        await other._load_startup_state()
        self.assertFalse(other.ccgram_enabled)

    async def test_old_buttons_and_ai(self):
        s = self.service
        await s._set_ccgram(True)
        s._get_session = AsyncMock()
        await self.click("quick:mute")
        await s._run_quick_action(7, ".type a")
        await s._handle_dm({"from": {"id": 7}, "chat": {"type": "private", "id": 7},
                            "text": ".type a", "message_id": 2})
        s._get_session.assert_not_awaited()
        s._save_message_snapshot = AsyncMock()
        s._remember_chat_safely = AsyncMock()
        s._set_ai_mode = AsyncMock()
        s._delete_message = AsyncMock()
        await s._handle_business_message({"business_connection_id": "test", "chat": {"id": 42, "type": "private"},
                                          "from": {"id": 7}, "message_id": 4, "text": ".решала"})
        await asyncio.sleep(0)
        s._save_message_snapshot.assert_awaited_once()
        s._set_ai_mode.assert_awaited_once_with("test", 42, "reshala")

    async def test_group_scope_and_reenable(self):
        monitor = self.monitor
        monitor._edit_group_command = AsyncMock()
        monitor._group_mute_until = {(7, -20): (999, 8), (9, -20): (999, 9)}
        event = SimpleNamespace(message=SimpleNamespace(message=".flip abc", id=3))
        await self.service._set_ccgram(True)
        self.assertEqual(set(monitor._group_mute_until), {(9, -20)})
        self.assertFalse(await monitor._handle_group_command(None, event, -20, None, 7))
        self.assertTrue(await monitor._handle_group_command(None, event, -20, None, 9))
        await self.service._set_ccgram(False)
        self.assertTrue(await monitor._handle_group_command(None, event, -20, None, 7))
        self.assertEqual(monitor._edit_group_command.await_count, 2)

    async def test_failed_write_does_not_change_runtime(self):
        self.service._db = AsyncMock(side_effect=RuntimeError("storage unavailable"))
        with self.assertRaises(RuntimeError):
            await self.service._set_ccgram(True)
        self.assertFalse(self.service.ccgram_enabled)
        self.assertIsNone(self.monitor._ccgram_owner)
