"""Android selected text, using a local SIWC stub and synthetic device."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from src.services.agent.session_store import AgentSessionStore
from src.services.native_device_auth_store import NativeDeviceAuthStore
from src.services.secretary_mini_app_service import SecretaryMiniAppService


class SelectedText(unittest.IsolatedAsyncioTestCase):
    path = "/api/secretary/ai/ask"
    auth = {"Authorization": "Bearer fixture"}

    async def asyncSetUp(self):
        self.sent = []
        self.tools = []

        async def respond(request):
            data = await request.json()
            self.sent.append(data)
            return web.json_response({"request_id": data["request_id"], "ok": True, "status": "completed",
                                      "text": "Результат", "output_items": [], "tool_calls": self.tools})

        async def db(fn):
            return fn(None)

        upstream = web.Application()
        upstream.router.add_post("/respond", respond)
        remote = TestServer(upstream)
        await remote.start_server()
        self.addAsyncCleanup(remote.close)
        cfg = SimpleNamespace(secretary_owner_user_id=7, agent_enabled=True,
                              chatgpt_agent_url=str(remote.make_url("/respond")), chatgpt_agent_token="offline")
        self.api = SecretaryMiniAppService(cfg, SimpleNamespace(_db=db, agent_emergency_stopped=False), None)
        app = web.Application()
        self.api.register(app)
        self.client = TestClient(TestServer(app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)
        owner = patch.object(NativeDeviceAuthStore, "owner_for_token", return_value=7)
        self.owner = owner.start()
        self.addCleanup(owner.stop)
        budget = patch.object(AgentSessionStore, "request_budget_enabled", return_value=False)
        budget.start()
        self.addCleanup(budget.stop)

    async def test_text_only_no_tools(self):
        data = {"text": "Фрагмент", "instruction": "Кратко"}
        response = await self.client.post(self.path, json=data, headers=self.auth)
        self.assertEqual(await response.json(), {"answer": "Результат"})
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0]["tools"], [])
        self.assertEqual(self.sent[0]["user_id"], 7)
        self.assertEqual(json.loads(self.sent[0]["input"][1]["content"]), data)

    async def test_device_owner_and_limits(self):
        data = {"text": "x"}
        self.assertEqual((await self.client.post(self.path, json=data)).status, 401)
        self.owner.return_value = None
        self.assertEqual((await self.client.post(self.path, json=data, headers=self.auth)).status, 401)
        self.owner.return_value = 8
        self.assertEqual((await self.client.post(self.path, json=data, headers=self.auth)).status, 403)
        self.owner.return_value = 7
        for invalid in [{"text": " "}, {"text": "z"*12001}, {"text": "abc", "tools": []},
                        {"text": "a", "instruction": "b"*2001}]:
            self.assertEqual((await self.client.post(self.path, json=invalid, headers=self.auth)).status, 400)
        self.api.secretary.agent_emergency_stopped = True
        self.assertEqual((await self.client.post(self.path, json=data, headers=self.auth)).status, 409)
        self.assertFalse(self.sent)

    async def test_no_tool_execution_or_parallel_request(self):
        self.api._text_busy = True
        response = await self.client.post(self.path, json={"text": "X"}, headers=self.auth)
        self.assertEqual(response.status, 429)
        self.api._text_busy = False
        self.tools = [{"name": "unexpected"}]
        response = await self.client.post(self.path, json={"text": "X"}, headers=self.auth)
        self.assertEqual(response.status, 502)
        self.assertFalse(self.api._text_busy)
        self.assertEqual(len(self.sent), 1)
