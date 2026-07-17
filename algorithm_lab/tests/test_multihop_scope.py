# -*- coding: utf-8 -*-
from __future__ import annotations

import unittest
from unittest.mock import Mock, patch

from app.agent.tools import execute_tool_structured
from app.agent.multihop.retrieval import (
    RetrievalPolicyError,
    execute_scoped_tool,
    sanitize_tool_arguments,
)
from app.agent.multihop.schemas import ExecutionScope
from app.agent.types import ToolResult


def _successful_result(tool_name: str) -> ToolResult:
    return ToolResult(
        ok=True,
        tool=tool_name,
        text_for_llm="mocked result",
    )


class ExecutionScopeTests(unittest.TestCase):
    def test_existing_agent_meeting_tools_fail_closed_without_user_scope(self):
        search = Mock()
        records = Mock()
        with (
            patch("app.agent.tools._tool_search_meetings_structured", search),
            patch("app.agent.tools._tool_query_meeting_records_structured", records),
        ):
            search_result = execute_tool_structured(
                "search_meetings", {"query": "project"}, None
            )
            records_result = execute_tool_structured(
                "query_meeting_records", {"record_type": "meetings"}, "  "
            )

        self.assertFalse(search_result.ok)
        self.assertFalse(records_result.ok)
        self.assertEqual(search_result.error, "missing user scope")
        search.assert_not_called()
        records.assert_not_called()

    def test_missing_user_id_fails_closed_before_tool_execution(self):
        executor = Mock(return_value=_successful_result("search_meetings"))

        for scope in (ExecutionScope(), ExecutionScope(session_id="session-1")):
            with self.subTest(scope=scope):
                with self.assertRaisesRegex(
                    RetrievalPolicyError, "requires a non-empty execution scope user_id"
                ):
                    execute_scoped_tool(
                        "search_meetings",
                        {"query": "status"},
                        scope,
                        tool_executor=executor,
                    )

        executor.assert_not_called()

    def test_planner_identity_arguments_are_removed_case_insensitively(self):
        raw = {
            "query": "status",
            "user_id": "attacker-1",
            "USER_ID": "attacker-2",
            "owner_id": "attacker-3",
            "tenant_id": "attacker-4",
            "scope": {"user_id": "attacker-5"},
            "unapproved": "ignored",
        }

        cleaned = sanitize_tool_arguments("search_meetings", raw)

        self.assertEqual(cleaned, {"query": "status"})
        self.assertEqual(raw["user_id"], "attacker-1")

    def test_tool_always_receives_server_scope_user_id(self):
        scope = ExecutionScope(user_id="server-user", session_id="session-1")
        cases = [
            (
                "search_meetings",
                {"query": "later status", "user_id": "attacker"},
                {"query": "later status"},
            ),
            (
                "query_meeting_records",
                {
                    "record_type": "decisions",
                    "keyword": "API",
                    "user_id": "attacker",
                },
                {"record_type": "decisions", "keyword": "API"},
            ),
        ]

        for tool_name, arguments, expected_arguments in cases:
            with self.subTest(tool_name=tool_name):
                executor = Mock(return_value=_successful_result(tool_name))

                result = execute_scoped_tool(
                    tool_name,
                    arguments,
                    scope,
                    tool_executor=executor,
                )

                self.assertTrue(result.ok)
                executor.assert_called_once_with(
                    tool_name, expected_arguments, "server-user"
                )

    def test_unapproved_tool_fails_before_tool_execution(self):
        executor = Mock(return_value=_successful_result("web_search"))

        with self.assertRaisesRegex(RetrievalPolicyError, "not allowed"):
            execute_scoped_tool(
                "web_search",
                {"query": "anything", "user_id": "attacker"},
                ExecutionScope(user_id="server-user"),
                tool_executor=executor,
            )

        executor.assert_not_called()


if __name__ == "__main__":
    unittest.main()
