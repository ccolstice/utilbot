from __future__ import annotations

import unittest

from src.services.agent.controller import answer_selected_group_question


class FakeAgentClient:
    def __init__(self):
        self.calls = []

    async def respond(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) == 1:
            return {
                "tool_calls": [{
                    "name": "list_selected_groups",
                    "arguments": "{}",
                    "call_id": "call-list",
                }],
                "output_items": [{
                    "type": "function_call",
                    "name": "list_selected_groups",
                    "arguments": "{}",
                    "call_id": "call-list",
                }],
                "text": "",
            }
        self.final_input = kwargs["input_items"]
        return {"tool_calls": [], "output_items": [], "text": "Нашёл одну группу."}


class FakeTelethon:
    async def _require_agent_active(self):
        return None

    async def selected_groups(self):
        return [{"chat_id": -1001, "title": "Выбранная группа"}]


class AgentControllerTests(unittest.IsolatedAsyncioTestCase):
    async def test_function_rounds_reuse_durable_task_id_as_siwc_continuation_key(self):
        client = FakeAgentClient()
        answer = await answer_selected_group_question(
            client,
            FakeTelethon(),
            12345,
            "Какие группы выбраны?",
            task_id="durable-task-123",
        )

        self.assertEqual(answer, "Нашёл одну группу.")
        self.assertEqual(len(client.calls), 2)
        self.assertEqual(
            [call["request_id"] for call in client.calls],
            ["agent-task-durable-task-123"] * 2,
        )
        self.assertTrue(any(item.get("type") == "function_call_output" for item in client.final_input))


if __name__ == "__main__":
    unittest.main()
