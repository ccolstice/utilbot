import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.services.secretary_mini_app_service import SecretaryMiniAppService
from src.services import native_device_auth_store as store


class NativeSplitTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "native-test.sqlite3"
        self.enterContext(patch.object(store, "_TABLES_READY", False))
        self.enterContext(patch("src.db.database.get_connection", self.connect))
        secretary = SimpleNamespace(_db=self.db)
        self.s = SecretaryMiniAppService(SimpleNamespace(secretary_owner_user_id=43), secretary, object())
        self.v = SecretaryMiniAppService(SimpleNamespace(owner_user_ids={43}, allowed_user_ids={43}), None, None, vault=object())
        self.secretary = await self.client(self.s.register)
        self.vault = await self.client(self.v.register_vault)

    def connect(self):
        conn = sqlite3.connect(self.path)
        conn.row_factory = sqlite3.Row
        return conn

    async def db(self, fn):
        with closing(self.connect()) as conn, conn:
            return fn(conn)

    async def client(self, register):
        app = web.Application()
        register(app)
        client = TestClient(TestServer(app))
        await client.start_server()
        self.addAsyncCleanup(client.close)
        return client

    async def test_discovery_only_returns_public_name(self):
        self.s.secretary.public_bot_username = "ExampleBot"
        response = await self.secretary.get("/api/secretary/device/info")
        self.assertEqual(await response.json(), {"username": "ExampleBot"})

    async def test_roles_and_revocation(self):
        with self.assertRaises(PermissionError):
            await self.s.issue_native_pair_code(44)
        path = "/api/secretary/device/exchange"
        code = await self.s.issue_native_pair_code(43)
        self.assertEqual((await self.vault.post(path, json={})).status, 404)
        self.assertEqual((await self.secretary.post("/api/native/vault", json={})).status, 404)
        response = await self.secretary.post(path, json={"code":code})
        self.assertEqual(response.status, 200)
        auth = await response.json()
        self.assertEqual((await self.secretary.post(path, json={"code":code})).status, 401)
        headers = {"Authorization":"Bearer " + auth["access_token"]}
        devices = "/api/secretary/devices"
        self.assertEqual((await self.secretary.get(devices, headers=headers)).status, 200)
        async def open_vault(account):
            return await self.vault.post("/api/native/vault",headers=headers,json={"account":account,"action":"list"})
        self.assertEqual((await open_vault(44)).status, 403)
        with patch("src.services.secretary_mini_app_service.vault_request",return_value={"items":[]}) as action:
            self.assertEqual((await open_vault(43)).status, 200)
            action.assert_called_once()
            self.v.settings.owner_user_ids = {44}
            self.assertEqual((await open_vault(43)).status, 403)
            self.v.settings.owner_user_ids = {43}
        self.assertEqual((await self.secretary.delete(devices+"/"+auth["device_id"],headers=headers)).status, 200)
        self.assertEqual((await open_vault(43)).status, 401)

    async def test_vault_round_trip(self):
        from src.db import database
        self.enterContext(patch.object(database, "DATABASE_FILE", self.path))
        self.enterContext(patch.object(database, "DATABASE_BACKEND", "sqlite"))
        database.init_db()
        code = await self.s.issue_native_pair_code(43)
        exchange = await self.secretary.post("/api/secretary/device/exchange", json={"code":code})
        auth = await exchange.json()
        self.s.settings.agent_enabled = False
        self.s.settings.agent_allow_reactions = False
        self.s.settings.bot_role = "secretary"
        self.s.agent = SimpleNamespace(enabled=False)
        headers = {"Authorization":"Bearer "+auth["access_token"]}
        state = await self.secretary.get("/api/secretary/state", headers=headers)
        self.assertEqual(state.status, 200)
        data = await state.json()
        self.assertEqual(data["selected_account_id"], 43)
        self.assertTrue(data["agent"]["account_commands_here"])
        self.assertEqual((await self.secretary.get("/api/secretary/state?account_id=44",headers=headers)).status,400)
        async def vault(action, **kwargs):
            result = await self.vault.post("/api/native/vault", json={"account":43,"action":action,**kwargs},
                                           headers={"Authorization":"Bearer "+auth["access_token"]})
            self.assertEqual(result.status, 200)
            return await result.json()
        folder = await vault("folder", value="Чтение")
        note = await vault("note", value="Тестовая запись")
        await vault("move", id=note["id"], folder=folder["id"])
        await vault("favorite", id=note["id"])
        result = await vault("list", value="ТЕСТОВАЯ", folder=folder["id"], mode="favorite")
        self.assertEqual([x["id"] for x in result["items"]], [note["id"]])
        self.assertEqual((await vault("list", value="Нет совпадений"))["items"], [])
        with closing(self.connect()) as conn, conn:
            conn.executemany("INSERT INTO vault_items(user_id,folder_id,kind,content) VALUES (43,?,'text',?)",
                             [(folder["id"], "other") for _ in range(100)])
        first = await vault("list", value="ТЕСТОВАЯ")
        self.assertEqual(first["items"], [])
        self.assertTrue(first["more"])
        second = await vault("list", value="ТЕСТОВАЯ",before=first["next_before"])
        self.assertEqual([x["id"] for x in second["items"]], [note["id"]])

    async def test_reaction_profile(self):
        from src.db import database
        self.enterContext(patch.object(database, "DATABASE_FILE", self.path))
        self.enterContext(patch.object(database, "DATABASE_BACKEND", "sqlite"))
        self.enterContext(patch("src.services.agent.session_store.get_connection", self.connect))
        database.init_db()
        await self.db(lambda c: c.execute(
            "INSERT INTO agent_telegram_sessions VALUES (43,43,NULL,'test',0)"))
        changes = []
        self.s.secretary.agent_reaction_preferences_changed_handler = lambda: changes.append(True)
        self.s.settings.agent_enabled = self.s.settings.agent_allow_reactions = True
        code = await self.s.issue_native_pair_code(43)
        exchange = await self.secretary.post("/api/secretary/device/exchange", json={"code": code})
        headers = {"Authorization": "Bearer " + (await exchange.json())["access_token"]}
        path = "/api/secretary/reactions/profile"
        data = dict(account_id=43, owner_enabled=True, owner_every=3, owner_emojis="🔥👍",
                    target_enabled=False, target_every=1, target_user_id=0, target_emojis="")
        async def save(**fields):
            return await self.secretary.post(path, headers=headers, json={**data, **fields})
        self.assertEqual((await self.secretary.post(path, json=data)).status, 401)
        self.assertEqual((await save(account_id=44)).status, 400)
        self.assertEqual((await save(target_enabled=True, target_user_id=44, target_emojis="👍")).status, 400)
        self.assertTrue((await (await save()).json())["changed"])
        self.assertFalse((await (await save()).json())["changed"])
        self.assertEqual((await save(owner_every=21)).status, 400)
        prefs = await self.secretary.get(path+"?account_id=43", headers=headers)
        profile = (await prefs.json())["reactions"]
        self.assertEqual(profile["owner_every"], 3)
        self.assertEqual(profile["owner_emojis"], ["🔥", "👍"])
        self.assertEqual(len(changes), 1)
        self.s.settings.agent_enabled = False
        self.assertEqual((await save()).status, 400)
        self.assertEqual((await save(owner_enabled=False)).status, 200)

    async def test_unpair_invalidates_pending_code(self):
        code = await self.s.issue_native_pair_code(43)
        await self.s.revoke_all_native_devices(43)
        response = await self.secretary.post("/api/secretary/device/exchange", json={"code": code})
        self.assertEqual(response.status, 401)

    async def test_expired_code(self):
        code = await self.s.issue_native_pair_code(43)
        await self.db(lambda conn: conn.execute("UPDATE secretary_native_pair_codes SET expires_at=1"))
        response = await self.secretary.post("/api/secretary/device/exchange",json={"code":code})
        self.assertEqual(response.status, 401)
