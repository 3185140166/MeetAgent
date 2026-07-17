# -*- coding: utf-8 -*-
from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, Mock

from app.agent.multihop.controller import build_tool_arguments, run_multihop_agent
from app.agent.multihop.schemas import (
    ExecutionScope,
    MultiHopPlan,
    PlanStep,
    SchemaValidationError,
)
from app.agent.types import Source, ToolResult


def _plan(*steps: dict, final_step_id: str) -> MultiHopPlan:
    return MultiHopPlan.from_dict(
        {
            "strategy": "retrieve the initial fact, follow its dependency, then reason",
            "steps": list(steps),
            "final_step_id": final_step_id,
        }
    )


def _step(
    step_id: str,
    goal: str,
    operation: str = "search_meetings",
    *,
    depends_on: list[str] | None = None,
) -> dict:
    return {
        "step_id": step_id,
        "goal": goal,
        "operation": operation,
        "depends_on": list(depends_on or []),
        "evidence_requirement": f"source-grounded evidence for {goal}",
    }


def _source(
    local_id: str,
    chunk_id: str,
    quote: str,
    *,
    create_time: str = "2026-07-15 10:30:00",
) -> Source:
    return Source(
        source_id=local_id,
        note_id=f"note-{chunk_id}",
        chunk_id=chunk_id,
        meeting_title="API review",
        create_time=create_time,
        speaker="Alice",
        quote=quote,
    )


def _tool_result(
    local_id: str,
    chunk_id: str,
    quote: str,
    *,
    create_time: str = "2026-07-15 10:30:00",
) -> ToolResult:
    return ToolResult(
        ok=True,
        tool="search_meetings",
        text_for_llm=f"[{local_id}] {quote}",
        sources=[
            _source(
                local_id,
                chunk_id,
                quote,
                create_time=create_time,
            )
        ],
    )


def _failed_tool_result() -> ToolResult:
    return ToolResult(
        ok=False,
        tool="search_meetings",
        text_for_llm="mocked retrieval failure",
        error="mocked retrieval failure",
    )


def _passing_verifier() -> AsyncMock:
    return AsyncMock(return_value={"passed": True, "issues": []})


class MultiHopControllerTests(unittest.IsolatedAsyncioTestCase):
    def test_structured_query_uses_one_entity_keyword_not_the_full_sentence(self):
        step = PlanStep.from_dict(
            _step(
                "S1",
                "查找与上海电视台合作有关的决策",
                "query_meeting_records",
            )
        )

        arguments = build_tool_arguments(
            step,
            "查找与上海电视台合作有关的决策",
        )

        self.assertEqual(arguments["record_type"], "decisions")
        self.assertEqual(arguments["keyword"], "上海电视台")

    async def test_serial_dependencies_feed_prior_fact_into_next_query_and_close_sources(self):
        plan = _plan(
            _step("S1", "find the original API field issue"),
            _step(
                "S2",
                "find the later verification result",
                depends_on=["S1"],
            ),
            _step("S3", "decide whether it was resolved", "reason", depends_on=["S2"]),
            final_step_id="S3",
        )
        tool_executor = Mock(
            side_effect=[
                _tool_result(
                    "local-a",
                    "chunk-a",
                    "The affected field was order_id.",
                    create_time="2026-07-01 10:30:00",
                ),
                _tool_result(
                    "local-b",
                    "chunk-b",
                    "order_id was fixed and verified.",
                    create_time="2026-07-15 10:30:00",
                ),
            ]
        )
        fact_extractor = AsyncMock(
            side_effect=[
                {
                    "facts": [
                        {
                            "content": "The affected field was order_id.",
                            "source_ids": ["S1"],
                            "status": "open",
                            "negated": False,
                        }
                    ]
                },
                {
                    "facts": [
                        {
                            "content": "order_id was fixed and verified.",
                            "source_ids": ["S2"],
                            "status": "resolved",
                            "negated": False,
                        }
                    ]
                },
            ]
        )
        answer_generator = AsyncMock(return_value="The order_id issue was resolved [S1][S2].")
        progress_events: list[dict] = []

        result = await run_multihop_agent(
            "Was the API field issue eventually resolved?",
            plan,
            ExecutionScope(user_id="server-user", session_id="session-1"),
            tool_executor=tool_executor,
            fact_extractor=fact_extractor,
            answer_generator=answer_generator,
            answer_verifier=_passing_verifier(),
            event_callback=progress_events.append,
            max_retrievals=3,
            max_retries=1,
        )

        self.assertEqual(tool_executor.call_count, 2)
        self.assertEqual(
            [event["type"] for event in progress_events],
            ["tool_start", "tool_done", "tool_start", "tool_done"],
        )
        first_call, second_call = tool_executor.call_args_list
        self.assertEqual(first_call.args[0], "search_meetings")
        self.assertEqual(first_call.args[2], "server-user")
        self.assertEqual(second_call.args[2], "server-user")
        self.assertNotIn("order_id", first_call.args[1]["query"])
        self.assertIn("order_id", second_call.args[1]["query"])
        self.assertIn("later verification result", second_call.args[1]["query"])

        trace = result["execution_trace"]
        self.assertEqual([step["status"] for step in trace["steps"]], ["completed"] * 3)
        self.assertEqual(trace["retrieval_count"], 2)
        self.assertEqual(trace["rewrite_count"], 0)
        self.assertTrue(trace["evidence_complete"])
        self.assertEqual(trace["stop_reason"], "completed")

        source_ids = {source["source_id"] for source in result["sources"]}
        answer_facts = [
            fact
            for fact in trace["facts"]
            if fact["fact_id"] in set(trace["answer_fact_ids"])
        ]
        self.assertEqual(source_ids, {"S1", "S2"})
        self.assertEqual(len(answer_facts), 2)
        self.assertTrue(
            all(set(fact["source_ids"]).issubset(source_ids) for fact in answer_facts)
        )
        self.assertEqual(result["answer"], "The order_id issue was resolved [S1][S2].")
        answer_payload = answer_generator.await_args.args[0][1]["content"]
        self.assertNotIn("note_id", answer_payload)
        self.assertNotIn("chunk_id", answer_payload)

    async def test_temporal_question_refuses_when_sources_have_no_later_time(self):
        plan = _plan(
            _step("S1", "find the original issue"),
            _step("S2", "find the later status", depends_on=["S1"]),
            _step("S3", "decide whether it changed", "reason", depends_on=["S2"]),
            final_step_id="S3",
        )
        tool_executor = Mock(
            side_effect=[
                _tool_result("local-a", "chunk-a", "The issue was open."),
                _tool_result("local-b", "chunk-b", "The issue was resolved."),
            ]
        )
        fact_extractor = AsyncMock(
            side_effect=[
                {
                    "facts": [
                        {
                            "content": "The issue was open.",
                            "source_ids": ["S1"],
                            "status": "open",
                            "negated": False,
                        }
                    ]
                },
                {
                    "facts": [
                        {
                            "content": "The issue was resolved.",
                            "source_ids": ["S2"],
                            "status": "resolved",
                            "negated": False,
                        }
                    ]
                },
            ]
        )

        answer_generator = AsyncMock(return_value="证据时间不足，无法确认。[S1][S2]")
        result = await run_multihop_agent(
            "这个问题后来解决了吗？",
            plan,
            ExecutionScope(user_id="server-user"),
            tool_executor=tool_executor,
            fact_extractor=fact_extractor,
            answer_generator=answer_generator,
            answer_verifier=_passing_verifier(),
        )

        trace = result["execution_trace"]
        self.assertFalse(trace["evidence_complete"])
        self.assertEqual(trace["stop_reason"], "insufficient_evidence")
        self.assertIn("仍缺少", result["answer"])
        self.assertIn("时间关系", result["answer"])
        answer_generator.assert_not_awaited()

    async def test_hard_budget_caps_retrievals_at_three_and_rewrites_at_one(self):
        plan = _plan(
            _step("S1", "find initial issue"),
            _step("S2", "find later status", depends_on=["S1"]),
            _step("S3", "combine both branches", "reason", depends_on=["S2"]),
            final_step_id="S3",
        )
        tool_executor = Mock(
            side_effect=[
                _tool_result("local-a", "chunk-a", "The initial issue was open."),
                _failed_tool_result(),
                _failed_tool_result(),
            ]
        )
        query_rewriter = AsyncMock(return_value="rewritten initial issue query")
        fact_extractor = AsyncMock(
            return_value={
                "facts": [
                    {
                        "content": "The initial issue was open.",
                        "source_ids": ["S1"],
                        "status": "open",
                        "negated": False,
                    }
                ]
            }
        )
        answer_generator = AsyncMock(return_value="must not be used")

        result = await run_multihop_agent(
            "What changed between the two meetings?",
            plan,
            ExecutionScope(user_id="server-user"),
            tool_executor=tool_executor,
            fact_extractor=fact_extractor,
            query_rewriter=query_rewriter,
            answer_generator=answer_generator,
            answer_verifier=_passing_verifier(),
            max_retrievals=999,
            max_retries=999,
        )

        trace = result["execution_trace"]
        self.assertEqual(tool_executor.call_count, 3)
        self.assertEqual(len(result["tool_calls_log"]), 3)
        self.assertEqual(trace["retrieval_count"], 3)
        self.assertEqual(trace["max_retrievals"], 3)
        self.assertEqual(trace["rewrite_count"], 1)
        query_rewriter.assert_awaited_once()
        fact_extractor.assert_awaited_once()
        answer_generator.assert_not_awaited()
        self.assertEqual(trace["steps"][2]["status"], "blocked")
        self.assertFalse(trace["evidence_complete"])

    async def test_effective_budget_rejects_plan_before_any_execution(self):
        plan = _plan(
            _step("S1", "first hop"),
            _step("S2", "second hop", depends_on=["S1"]),
            _step("S3", "third hop", depends_on=["S2"]),
            final_step_id="S3",
        )
        tool_executor = Mock()
        fact_extractor = AsyncMock()

        with self.assertRaisesRegex(SchemaValidationError, "effective retrieval budget"):
            await run_multihop_agent(
                "Trace three dependent meetings",
                plan,
                ExecutionScope(user_id="server-user"),
                max_retrievals=2,
                tool_executor=tool_executor,
                fact_extractor=fact_extractor,
            )

        tool_executor.assert_not_called()
        fact_extractor.assert_not_awaited()

    async def test_retry_is_skipped_when_budget_is_needed_for_remaining_hops(self):
        plan = _plan(
            _step("S1", "first hop"),
            _step("S2", "second hop", depends_on=["S1"]),
            _step("S3", "third hop", depends_on=["S2"]),
            final_step_id="S3",
        )
        tool_executor = Mock(return_value=_failed_tool_result())
        query_rewriter = AsyncMock(return_value="rewritten first hop")

        result = await run_multihop_agent(
            "Trace three dependent meetings",
            plan,
            ExecutionScope(user_id="server-user"),
            max_retrievals=3,
            max_retries=1,
            tool_executor=tool_executor,
            fact_extractor=AsyncMock(),
            query_rewriter=query_rewriter,
            answer_verifier=_passing_verifier(),
        )

        self.assertEqual(tool_executor.call_count, 1)
        query_rewriter.assert_not_awaited()
        self.assertEqual(result["execution_trace"]["rewrite_count"], 0)
        self.assertIn(
            "reserve required hops",
            result["execution_trace"]["steps"][0]["error"],
        )

    async def test_unknown_citations_and_second_verifier_failure_use_safe_fallback(self):
        plan = _plan(
            _step("S1", "find the initial state"),
            _step("S2", "find the dependent final state", depends_on=["S1"]),
            _step("S3", "synthesize", "reason", depends_on=["S1", "S2"]),
            final_step_id="S3",
        )
        tool_executor = Mock(
            side_effect=[
                _tool_result(
                    "local-a",
                    "chunk-a",
                    "The issue was open.",
                    create_time="2026-07-01 09:00:00",
                ),
                _tool_result(
                    "local-b",
                    "chunk-b",
                    "The issue was resolved.",
                    create_time="2026-07-15 09:00:00",
                ),
            ]
        )
        fact_extractor = AsyncMock(
            side_effect=[
                {"facts": [{"content": "The issue was open.", "source_ids": ["S1"], "status": "", "negated": False}]},
                {"facts": [{"content": "The issue was resolved.", "source_ids": ["S2"], "status": "", "negated": False}]},
            ]
        )
        verifier = AsyncMock(side_effect=[{"passed": True}, {"passed": True}])
        rewriter = AsyncMock(return_value="Still unsupported [S999].")

        result = await run_multihop_agent(
            "What was the final state?",
            plan,
            ExecutionScope(user_id="server-user"),
            tool_executor=tool_executor,
            fact_extractor=fact_extractor,
            answer_generator=AsyncMock(return_value="Unsupported [S999]."),
            answer_verifier=verifier,
            verification_rewriter=rewriter,
        )

        self.assertNotIn("S999", result["answer"])
        self.assertIn("[S1]", result["answer"])
        self.assertIn("[S2]", result["answer"])
        self.assertTrue(result["verification"]["safe_fallback_applied"])
        self.assertEqual(verifier.await_count, 2)
        rewriter.assert_awaited_once()

    async def test_verifier_infrastructure_error_fails_closed(self):
        plan = _plan(
            _step("S1", "find the initial state"),
            _step("S2", "find the dependent final state", depends_on=["S1"]),
            _step("S3", "synthesize", "reason", depends_on=["S1", "S2"]),
            final_step_id="S3",
        )
        tool_executor = Mock(
            side_effect=[
                _tool_result("local-a", "chunk-a", "The issue was open."),
                _tool_result("local-b", "chunk-b", "The issue was resolved."),
            ]
        )
        fact_extractor = AsyncMock(
            side_effect=[
                {"facts": [{"content": "The issue was open.", "source_ids": ["S1"], "status": "", "negated": False}]},
                {"facts": [{"content": "The issue was resolved.", "source_ids": ["S2"], "status": "", "negated": False}]},
            ]
        )
        rewriter = AsyncMock(return_value="must not run")

        result = await run_multihop_agent(
            "What was decided?",
            plan,
            ExecutionScope(user_id="server-user"),
            tool_executor=tool_executor,
            fact_extractor=fact_extractor,
            answer_generator=AsyncMock(
                return_value="An unsupported claim with a legal citation [S1]."
            ),
            answer_verifier=AsyncMock(
                return_value={"passed": True, "error": "verifier offline"}
            ),
            verification_rewriter=rewriter,
        )

        self.assertNotIn("unsupported claim", result["answer"])
        self.assertTrue(result["verification"]["verifier_unavailable"])
        self.assertTrue(result["verification"]["safe_fallback_applied"])
        rewriter.assert_not_awaited()

    async def test_failed_dependency_blocks_downstream_and_refuses_without_evidence(self):
        plan = _plan(
            _step("S1", "find the issue"),
            _step("S2", "find its resolution", depends_on=["S1"]),
            final_step_id="S2",
        )
        tool_executor = Mock(return_value=_failed_tool_result())
        fact_extractor = AsyncMock()
        answer_generator = AsyncMock(return_value="unsupported answer")

        result = await run_multihop_agent(
            "Was it resolved?",
            plan,
            ExecutionScope(user_id="server-user"),
            tool_executor=tool_executor,
            fact_extractor=fact_extractor,
            answer_generator=answer_generator,
            answer_verifier=_passing_verifier(),
            max_retries=0,
        )

        trace = result["execution_trace"]
        self.assertEqual(tool_executor.call_count, 1)
        self.assertEqual(trace["steps"][0]["status"], "failed")
        self.assertEqual(trace["steps"][1]["status"], "blocked")
        self.assertIn("dependency failed", trace["steps"][1]["error"])
        self.assertFalse(trace["evidence_complete"])
        self.assertEqual(trace["answer_fact_ids"], [])
        self.assertEqual(result["sources"], [])
        self.assertTrue(result["draft_answer"].strip())
        self.assertIn("仍缺少", result["draft_answer"])
        self.assertNotEqual(result["answer"], "unsupported answer")
        answer_generator.assert_not_awaited()
        fact_extractor.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
