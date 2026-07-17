# -*- coding: utf-8 -*-
from __future__ import annotations

import unittest
from unittest.mock import AsyncMock, patch

from app.agent import dispatch
from app.agent.multihop.planner import PlanResult
from app.agent.multihop.router import RouteResult
from app.agent.multihop.schemas import MultiHopPlan, RouteDecision


def _plan() -> MultiHopPlan:
    return MultiHopPlan.from_dict(
        {
            "strategy": "retrieve evidence, then reason",
            "steps": [
                {
                    "step_id": "S1",
                    "goal": "find the meeting evidence",
                    "operation": "search_meetings",
                    "depends_on": [],
                    "evidence_requirement": "one source-grounded excerpt",
                },
                {
                    "step_id": "S2",
                    "goal": "find the dependent later evidence",
                    "operation": "search_meetings",
                    "depends_on": ["S1"],
                    "evidence_requirement": "a later excerpt grounded in S1",
                },
                {
                    "step_id": "S3",
                    "goal": "answer from both evidence steps",
                    "operation": "reason",
                    "depends_on": ["S1", "S2"],
                    "evidence_requirement": "a conclusion grounded in S1 and S2",
                },
            ],
            "final_step_id": "S3",
        }
    )


def _multihop_route(confidence: float = 0.95) -> RouteResult:
    return RouteResult(
        decision=RouteDecision(
            route="meeting_multihop",
            confidence=confidence,
            reason="the question needs dependent meeting evidence",
        )
    )


def _react_route(confidence: float = 0.5) -> RouteResult:
    return RouteResult(
        decision=RouteDecision(
            route="react",
            confidence=confidence,
            reason="multi-hop confidence is below the threshold",
        )
    )


def _react_result() -> dict:
    return {
        "answer": "react answer",
        "tool_calls_log": [],
        "sources": [],
        "verification": {"passed": True},
        "history": [],
    }


def _multihop_result(*, answer: str = "multi-hop answer") -> dict:
    return {
        "answer": answer,
        "tool_calls_log": [],
        "sources": [],
        "verification": {"passed": True},
        "history": [],
        "execution_trace": {
            "mode": "stride_lite",
            "steps": [],
            "facts": [],
            "evidence_complete": True,
        },
    }


class MultiHopDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_feature_flag_uses_existing_react_path_only(self):
        history = [{"role": "user", "content": "earlier"}]
        memory = {"session": ["context"]}
        with (
            patch.object(dispatch.config, "MULTIHOP_ENABLED", False),
            patch("app.agent.dispatch.run_agent", new_callable=AsyncMock) as react,
            patch("app.agent.dispatch.route_question", new_callable=AsyncMock) as router,
            patch("app.agent.dispatch.plan_question", new_callable=AsyncMock) as planner,
            patch("app.agent.dispatch.run_multihop_agent", new_callable=AsyncMock) as controller,
        ):
            react.return_value = _react_result()
            result = await dispatch.run_agent_auto(
                "simple question",
                user_id="user-1",
                history=history,
                memory_context=memory,
                max_turns=7,
            )

        react.assert_awaited_once_with(
            "simple question",
            user_id="user-1",
            history=history,
            memory_context=memory,
            max_turns=7,
        )
        router.assert_not_awaited()
        planner.assert_not_awaited()
        controller.assert_not_awaited()
        self.assertEqual(result["execution_mode"], "react")
        self.assertEqual(result["execution_trace"]["selected_mode"], "react")

    async def test_low_confidence_route_falls_back_before_planning(self):
        with (
            patch.object(dispatch.config, "MULTIHOP_ENABLED", True),
            patch("app.agent.dispatch.run_agent", new_callable=AsyncMock) as react,
            patch("app.agent.dispatch.route_question", new_callable=AsyncMock) as router,
            patch("app.agent.dispatch.plan_question", new_callable=AsyncMock) as planner,
            patch("app.agent.dispatch.run_multihop_agent", new_callable=AsyncMock) as controller,
        ):
            react.return_value = _react_result()
            router.return_value = _react_route(0.6)
            result = await dispatch.run_agent_auto("possibly complex", user_id="user-1")

        router.assert_awaited_once()
        planner.assert_not_awaited()
        controller.assert_not_awaited()
        react.assert_awaited_once()
        self.assertEqual(result["execution_mode"], "react")
        self.assertEqual(result["execution_trace"]["route"]["confidence"], 0.6)

    async def test_planner_failure_falls_back_to_react(self):
        with (
            patch.object(dispatch.config, "MULTIHOP_ENABLED", True),
            patch("app.agent.dispatch.run_agent", new_callable=AsyncMock) as react,
            patch("app.agent.dispatch.route_question", new_callable=AsyncMock) as router,
            patch("app.agent.dispatch.plan_question", new_callable=AsyncMock) as planner,
            patch("app.agent.dispatch.run_multihop_agent", new_callable=AsyncMock) as controller,
        ):
            react.return_value = _react_result()
            router.return_value = _multihop_route()
            planner.return_value = PlanResult(
                plan=None,
                fallback_required=True,
                error="invalid multi-hop plan",
            )
            result = await dispatch.run_agent_auto("complex question", user_id="user-1")

        controller.assert_not_awaited()
        react.assert_awaited_once()
        self.assertEqual(result["execution_mode"], "react")
        self.assertEqual(result["execution_trace"]["fallback_reason"], "invalid multi-hop plan")

    async def test_controller_exception_falls_back_to_react(self):
        with (
            patch.object(dispatch.config, "MULTIHOP_ENABLED", False),
            patch("app.agent.dispatch.run_agent", new_callable=AsyncMock) as react,
            patch("app.agent.dispatch.route_question", new_callable=AsyncMock) as router,
            patch("app.agent.dispatch.plan_question", new_callable=AsyncMock) as planner,
            patch("app.agent.dispatch.run_multihop_agent", new_callable=AsyncMock) as controller,
        ):
            react.return_value = _react_result()
            planner.return_value = PlanResult(plan=_plan())
            controller.side_effect = RuntimeError("simulated controller failure")
            result = await dispatch.run_agent_auto(
                "complex question",
                user_id="user-1",
                force_mode="meeting_multihop",
            )

        router.assert_not_awaited()
        controller.assert_awaited_once()
        react.assert_awaited_once()
        self.assertEqual(result["execution_mode"], "react")
        self.assertEqual(
            result["execution_trace"]["fallback_reason"],
            "controller_failed:RuntimeError",
        )

    async def test_force_meeting_multihop_bypasses_router_for_offline_tests(self):
        with (
            patch.object(dispatch.config, "MULTIHOP_ENABLED", False),
            patch("app.agent.dispatch.run_agent", new_callable=AsyncMock) as react,
            patch("app.agent.dispatch.route_question", new_callable=AsyncMock) as router,
            patch("app.agent.dispatch.plan_question", new_callable=AsyncMock) as planner,
            patch("app.agent.dispatch.run_multihop_agent", new_callable=AsyncMock) as controller,
        ):
            planner.return_value = PlanResult(plan=_plan())
            controller.return_value = _multihop_result()
            result = await dispatch.run_agent_auto(
                "complex question",
                user_id="user-1",
                session_id="session-1",
                force_mode="meeting_multihop",
            )

        router.assert_not_awaited()
        planner.assert_awaited_once()
        controller.assert_awaited_once()
        react.assert_not_awaited()
        controller_scope = controller.await_args.args[2]
        self.assertEqual(controller_scope.user_id, "user-1")
        self.assertEqual(controller_scope.session_id, "session-1")
        self.assertEqual(result["execution_mode"], "stride_lite")
        self.assertEqual(result["execution_trace"]["route"]["route"], "meeting_multihop")

    async def test_stride_stream_preserves_events_and_done_contains_trace(self):
        long_answer = "A" * 95
        controller_result = _multihop_result(answer=long_answer)
        controller_result["tool_calls_log"] = [
            {
                "tool": "search_meetings",
                "arguments": {"query": "later status"},
                "step_id": "S1",
                "result_preview": "source evidence",
                "failed": False,
                "status": "done",
            }
        ]
        controller_result["sources"] = [{"source_id": "S1", "quote": "evidence"}]

        with (
            patch.object(dispatch.config, "MULTIHOP_ENABLED", False),
            patch("app.agent.dispatch.route_question", new_callable=AsyncMock) as router,
            patch("app.agent.dispatch.plan_question", new_callable=AsyncMock) as planner,
            patch("app.agent.dispatch.run_multihop_agent", new_callable=AsyncMock) as controller,
        ):
            planner.return_value = PlanResult(plan=_plan())
            controller.return_value = controller_result
            events = [
                event
                async for event in dispatch.run_agent_stream_auto(
                    "complex question",
                    user_id="user-1",
                    force_mode="meeting_multihop",
                )
            ]

        router.assert_not_awaited()
        self.assertEqual(
            [event["type"] for event in events],
            ["tool_start", "tool_done", "token", "token", "done"],
        )
        self.assertEqual(
            "".join(event["content"] for event in events if event["type"] == "token"),
            long_answer,
        )
        self.assertEqual(events[0]["step_id"], "S1")
        self.assertEqual(events[1]["status"], "done")
        done = events[-1]
        self.assertEqual(done["execution_mode"], "stride_lite")
        self.assertEqual(done["sources"][0]["source_id"], "S1")
        self.assertEqual(done["execution_trace"]["mode"], "stride_lite")
        self.assertEqual(done["execution_trace"]["route"]["route"], "meeting_multihop")


if __name__ == "__main__":
    unittest.main()
