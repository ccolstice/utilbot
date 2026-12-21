from __future__ import annotations

import unittest
import json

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

    async def search_archived_group_messages(self, query, limit, offset=0, *, peer_id=None):
        self.archive_search = (query, limit, offset)
        return {"messages": [{"message_id": 7, "text": "архивный фрагмент"}]}

    async def read_selected_messages(self, chat_id, limit, *, days, before_message_id):
        self.history_page = (chat_id, limit, days, before_message_id)
        return {"messages": [], "has_more": False}


class OneToolThenFinalClient:
    def __init__(self, name, arguments):
        self.name = name
        self.arguments = arguments
        self.calls = []

    async def respond(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) == 1:
            item = {"type": "function_call", "name": self.name,
                    "arguments": json.dumps(self.arguments), "call_id": "call-1"}
            return {"tool_calls": [{**item, "type": None}], "output_items": [item], "text": ""}
        self.final_input = kwargs["input_items"]
        return {"tool_calls": [], "output_items": [], "text": "Готово."}


class MaxRoundsClient:
    def __init__(self):
        self.calls = []
        self.round_sizes = [2, 2, 2, 2]

    async def respond(self, **kwargs):
        self.calls.append(kwargs)
        index = len(self.calls) - 1
        if index >= len(self.round_sizes):
            return {"tool_calls": [], "output_items": [], "text": "Готово."}
        items = [{"type": "function_call", "name": "list_selected_groups",
                  "arguments": "{}", "call_id": f"call-{index}-{position}"}
                 for position in range(self.round_sizes[index])]
        return {"tool_calls": items, "output_items": items, "text": ""}


class TwoPageHistoryClient:
    def __init__(self):
        self.calls = []

    async def respond(self, **kwargs):
        self.calls.append(kwargs)
        if len(self.calls) <= 2:
            cursor = 0 if len(self.calls) == 1 else 105
            call_id = f"history-{len(self.calls)}"
            item = {
                "type": "function_call", "name": "get_recent_group_messages",
                "arguments": json.dumps({
                    "chat_id": -1001, "days": 7, "limit": 50,
                    "before_message_id": cursor,
                }),
                "call_id": call_id,
            }
            return {"tool_calls": [{**item, "type": None}], "output_items": [item], "text": ""}
        self.final_input = kwargs["input_items"]
        return {"tool_calls": [], "output_items": [], "text": "Сводка по двум страницам."}


class TwoPageTelethon(FakeTelethon):
    def __init__(self):
        self.pages = []

    async def read_selected_messages(self, chat_id, limit, *, days, before_message_id):
        self.pages.append(before_message_id)
        return {
            "messages": [{"message_id": 200 - before_message_id, "text": f"page {len(self.pages)}"}],
            "has_more": len(self.pages) == 1,
            "next_before_message_id": 105 if len(self.pages) == 1 else None,
        }


class AgentControllerTests(unittest.IsolatedAsyncioTestCase):
    async def test_function_rounds_keep_task_trace_and_send_prior_tool_results(self):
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
            ["agent-task-durable-task-123-r1", "agent-task-durable-task-123-r2"],
        )
        self.assertTrue(any(item.get("type") == "function_call_output" for item in client.final_input))

    async def test_archive_search_tool_is_available_and_returns_indexed_archive_results(self):
        client = OneToolThenFinalClient("search_archived_group_messages", {"query": "LocalSend", "limit": 10, "offset": 0})
        telethon = FakeTelethon()
        answer = await answer_selected_group_question(client, telethon, 12345, "Найди LocalSend в архиве")
        self.assertEqual(answer, "Готово.")
        self.assertEqual(telethon.archive_search, ("LocalSend", 10, 0))
        self.assertTrue(any(item.get("type") == "function_call_output" and "архивный фрагмент" in item["output"]
                            for item in client.final_input))

    async def test_history_tool_passes_its_pagination_cursor_to_telethon(self):
        client = OneToolThenFinalClient("get_recent_group_messages", {
            "chat_id": -1001, "days": 7, "limit": 50, "before_message_id": 876,
        })
        telethon = FakeTelethon()
        await answer_selected_group_question(client, telethon, 12345, "Что обсуждали за неделю?")
        self.assertEqual(telethon.history_page, (-1001, 50, 7, 876))

    async def test_manual_agent_can_continue_history_on_a_second_page_before_synthesis(self):
        client = TwoPageHistoryClient()
        telethon = TwoPageTelethon()
        answer = await answer_selected_group_question(client, telethon, 12345, "Что обсуждали за неделю?")
        self.assertEqual(answer, "Сводка по двум страницам.")
        self.assertEqual(telethon.pages, [0, 105])
        tool_outputs = [item["output"] for item in client.final_input if item.get("type") == "function_call_output"]
        self.assertEqual(len(tool_outputs), 2)
        self.assertIn("page 1", tool_outputs[0])
        self.assertIn("page 2", tool_outputs[1])

    async def test_manual_query_stays_within_hourly_http_cap_and_eight_function_calls(self):
        client = MaxRoundsClient()
        answer = await answer_selected_group_question(client, FakeTelethon(), 12345, "Найди ответ")
        self.assertEqual(answer, "Готово.")
        self.assertEqual(len(client.calls), 5)


if __name__ == "__main__":
    unittest.main()
