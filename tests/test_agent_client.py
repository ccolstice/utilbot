from __future__ import annotations

import unittest
from unittest.mock import patch

from aiohttp import web

from src.services.agent.agent_client import AgentClient


class AgentClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_posts_owner_request_and_validates_completed_result(self):
        captured: dict = {}

        async def handler(request: web.Request) -> web.Response:
            captured["authorization"] = request.headers.get("Authorization")
            captured["body"] = await request.json()
            return web.json_response({
                "ok": True,
                "request_id": "req-1",
                "status": "completed",
                "text": "done",
                "tool_calls": [],
                "output_items": [],
            })

        app = web.Application()
        app.router.add_post("/internal/agent/respond", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        try:
            port = site._server.sockets[0].getsockname()[1]
            client = AgentClient(f"http://127.0.0.1:{port}/internal/agent/respond", "unit-test-token", request_budget_enabled=True)
            with patch("src.services.agent.agent_client.AgentRequestBudget.reserve", return_value=True):
                result = await client.respond(
                    user_id=123456,
                    request_id="req-1",
                    input_items=[{"role": "user", "content": "hello"}],
                    tools=[],
                )
        finally:
            await runner.cleanup()

        self.assertEqual(captured["authorization"], "Bearer unit-test-token")
        self.assertEqual(captured["body"]["user_id"], 123456)
        self.assertEqual(captured["body"]["request_id"], "req-1")
        self.assertEqual(result["text"], "done")

    def test_http_is_limited_to_loopback_and_credentials_are_required(self):
        with self.assertRaises(ValueError):
            AgentClient("http://example.com/internal/agent/respond", "token")
        with self.assertRaises(ValueError):
            AgentClient("https://example.com/internal/agent/respond", "")
        with self.assertRaises(ValueError):
            AgentClient("https://user:pass@example.com/internal/agent/respond", "token")


if __name__ == "__main__":
    unittest.main()
