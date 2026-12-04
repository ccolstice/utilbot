from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from src.services.agent.session_store import AgentSessionStore
from src.services.telethon_readonly_poc import TelethonReadonlyPoc


class SelectedHistoryServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_reads_selected_history_using_assigned_analysis_account(self):
        account_id = 123
        group_id = -100123
        entity = SimpleNamespace(title="Test group")
        client = SimpleNamespace()
        poc = object.__new__(TelethonReadonlyPoc)
        poc._settings = SimpleNamespace(secretary_owner_user_id=account_id)
        poc._client_account_ids = {id(client): account_id}
        poc._dialogs_by_account = {account_id: {group_id: entity}}
        poc._client_for_feature = AsyncMock(return_value=client)
        poc._ensure_owner_session = AsyncMock(return_value=True)
        poc.group_title = lambda requested_group_id: "Test group"
        expected_page = {"messages": [], "has_more": False}

        with (
            patch.object(AgentSessionStore, "selected_chat_ids", return_value={group_id}),
            patch("src.services.telethon_readonly_poc.read_history_page", new=AsyncMock(return_value=expected_page)) as read_page,
        ):
            result = await poc.read_selected_messages(group_id)

        self.assertEqual(result, {**expected_page, "title": "Test group"})
        poc._client_for_feature.assert_awaited_once_with("analysis")
        poc._ensure_owner_session.assert_awaited_once_with(client)
        read_page.assert_awaited_once()


if __name__ == "__main__":
    unittest.main()
