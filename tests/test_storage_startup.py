import unittest
from unittest.mock import AsyncMock, Mock, patch

import aiohttp

from src.db import database
from src.services.health_server import HealthServer
from src.services.storage_startup import wait_for_storage


class StorageStartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_quota_pauses_until_read_access_returns(self):
        server = HealthServer(host="127.0.0.1", port=0)
        server.status = "starting"
        await server.start()
        self.addAsyncCleanup(server.stop)
        url = f"http://127.0.0.1:{server._runner.addresses[0][1]}"
        initialize = Mock(side_effect=[RuntimeError("SQL read operations are forbidden"), None])
        restore = AsyncMock()
        async with aiohttp.ClientSession() as client:
            async def waiting(delay):
                self.assertEqual(delay, 900)
                restore.assert_not_awaited()
                async with client.get(url + "/health") as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual((await response.json())["status"], "database_blocked")
                for path in ("/ready", "/api/native/vault"):
                    async with client.get(url + path) as response:
                        self.assertEqual(response.status, 503)

            with patch("src.services.storage_startup.asyncio.sleep", side_effect=waiting):
                await wait_for_storage(server, "turso", initialize, restore)
            restore.assert_awaited_once()
            self.assertEqual(initialize.call_count, 2)
            server.status = "healthy"
            async with client.get(url + "/ready") as response:
                self.assertEqual(response.status, 200)

    async def test_schema_errors_are_not_hidden(self):
        with self.assertRaisesRegex(RuntimeError, "syntax"):
            await wait_for_storage(HealthServer(), "turso", Mock(side_effect=RuntimeError("syntax")))

    async def test_denied_read_closes_connection_before_ddl(self):
        conn = Mock()
        conn.execute.side_effect = RuntimeError("reads are blocked")
        with patch.object(database, "DATABASE_BACKEND", "turso"), patch.object(database, "get_connection", return_value=conn):
            with self.assertRaisesRegex(RuntimeError, "blocked"):
                database.init_db()
        conn.executescript.assert_not_called()
        conn.close.assert_called_once()
