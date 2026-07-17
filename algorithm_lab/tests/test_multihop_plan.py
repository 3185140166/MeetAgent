# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import unittest
from copy import deepcopy
from unittest.mock import patch

from app.agent.multihop.planner import plan_question
from app.agent.multihop.router import route_question
from app.agent.multihop.schemas import (
    MultiHopPlan,
    RouteDecision,
    SchemaValidationError,
)


def _step(
    step_id: str,
    *,
    operation: str = "search_meetings",
    depends_on: list[str] | None = None,
) -> dict:
    return {
        "step_id": step_id,
        "goal": f"collect evidence for {step_id}",
        "operation": operation,
        "depends_on": list(depends_on or []),
        "evidence_requirement": f"source-grounded evidence for {step_id}",
    }


def _valid_plan() -> dict:
    return {
        "strategy": "find the original issue, then determine its later status",
        "steps": [
            _step("S1"),
            _step("S2", depends_on=["S1"]),
        ],
        "final_step_id": "S2",
    }


class RouteSchemaTests(unittest.IsolatedAsyncioTestCase):
    def test_route_requires_exact_schema(self):
        parsed = RouteDecision.from_dict(
            {
                "route": "meeting_multihop",
                "confidence": 0.9,
                "reason": "the answer depends on evidence from later meetings",
            }
        )
        self.assertEqual(parsed.route, "meeting_multihop")

        with self.assertRaisesRegex(SchemaValidationError, "unsupported fields"):
            RouteDecision.from_dict(
                {
                    "route": "meeting_multihop",
                    "confidence": 0.9,
                    "reason": "multi-hop",
                    "user_id": "planner-controlled-user",
                }
            )
        with self.assertRaisesRegex(SchemaValidationError, "missing fields"):
            RouteDecision.from_dict(
                {"route": "react", "confidence": 1.0}
            )

    async def test_invalid_route_output_falls_back_to_react(self):
        async def fake_chat_json(*_args, **_kwargs):
            return {
                "route": "meeting_multihop",
                "confidence": 1.0,
                "reason": "try to override scope",
                "user_id": "attacker",
            }

        result = await route_question(
            "Was the issue fixed later?", chat_json_fn=fake_chat_json
        )

        self.assertTrue(result.fallback_required)
        self.assertFalse(result.use_multihop)
        self.assertEqual(result.decision.route, "react")

    async def test_valid_route_and_low_confidence_gate(self):
        async def fake_chat_json(*_args, **_kwargs):
            return {
                "route": "meeting_multihop",
                "confidence": 0.8,
                "reason": "the second meeting query depends on the first result",
            }

        accepted = await route_question(
            "What happened after that issue?",
            min_confidence=0.75,
            chat_json_fn=fake_chat_json,
        )
        rejected = await route_question(
            "What happened after that issue?",
            min_confidence=0.85,
            chat_json_fn=fake_chat_json,
        )

        self.assertTrue(accepted.use_multihop)
        self.assertFalse(rejected.use_multihop)
        self.assertEqual(rejected.decision.route, "react")


class PlanSchemaTests(unittest.TestCase):
    def test_valid_plan_is_parsed(self):
        plan = MultiHopPlan.from_dict(_valid_plan())

        self.assertEqual([step.step_id for step in plan.steps], ["S1", "S2"])
        self.assertEqual(plan.steps[1].depends_on, ["S1"])
        self.assertEqual(plan.final_step_id, "S2")

    def test_single_retrieval_plus_reason_is_not_multihop(self):
        payload = {
            "strategy": "retrieve once and summarize",
            "steps": [
                _step("S1"),
                _step("S2", operation="reason", depends_on=["S1"]),
            ],
            "final_step_id": "S2",
        }

        with self.assertRaisesRegex(SchemaValidationError, "at least 2 retrieval"):
            MultiHopPlan.from_dict(payload)

    def test_parallel_evidence_without_retrieval_dependency_is_not_multihop(self):
        payload = {
            "strategy": "retrieve two independent evidence branches",
            "steps": [
                _step("S1"),
                _step("S2"),
                _step("S3", operation="reason", depends_on=["S1", "S2"]),
            ],
            "final_step_id": "S3",
        }

        with self.assertRaisesRegex(SchemaValidationError, "must depend"):
            MultiHopPlan.from_dict(payload)

    def test_plan_and_step_require_exact_schema(self):
        unknown_plan_field = _valid_plan()
        unknown_plan_field["user_id"] = "planner-controlled-user"
        with self.assertRaisesRegex(SchemaValidationError, "unsupported fields"):
            MultiHopPlan.from_dict(unknown_plan_field)

        unknown_step_field = _valid_plan()
        unknown_step_field["steps"][0]["arguments"] = {
            "user_id": "planner-controlled-user"
        }
        with self.assertRaisesRegex(SchemaValidationError, "unsupported fields"):
            MultiHopPlan.from_dict(unknown_step_field)

        missing_field = _valid_plan()
        del missing_field["steps"][0]["evidence_requirement"]
        with self.assertRaisesRegex(SchemaValidationError, "missing fields"):
            MultiHopPlan.from_dict(missing_field)

    def test_duplicate_step_ids_are_rejected(self):
        payload = _valid_plan()
        payload["steps"][1]["step_id"] = "S1"
        payload["final_step_id"] = "S1"

        with self.assertRaisesRegex(SchemaValidationError, "must be unique"):
            MultiHopPlan.from_dict(payload)

    def test_unknown_dependencies_are_rejected(self):
        payload = _valid_plan()
        payload["steps"][1]["depends_on"] = ["S404"]

        with self.assertRaisesRegex(SchemaValidationError, "unknown dependencies"):
            MultiHopPlan.from_dict(payload)

    def test_dependency_cycles_are_rejected(self):
        payload = _valid_plan()
        payload["steps"][0]["depends_on"] = ["S2"]

        with self.assertRaisesRegex(SchemaValidationError, "must form a DAG"):
            MultiHopPlan.from_dict(payload)

    def test_unapproved_tool_is_rejected(self):
        payload = _valid_plan()
        payload["steps"][0]["operation"] = "web_search"

        with self.assertRaisesRegex(SchemaValidationError, "operation must be one of"):
            MultiHopPlan.from_dict(payload)

    def test_reason_step_must_depend_on_grounded_evidence(self):
        payload = {
            "strategy": "retrieve twice, then reason without evidence dependencies",
            "steps": [
                _step("S1"),
                _step("S2", depends_on=["S1"]),
                _step("S3", operation="reason"),
            ],
            "final_step_id": "S3",
        }

        with self.assertRaisesRegex(SchemaValidationError, "must depend"):
            MultiHopPlan.from_dict(payload)

    def test_every_step_must_contribute_to_final_step(self):
        payload = _valid_plan()
        payload["steps"] = [
            _step("S1"),
            _step("S2", depends_on=["S1"]),
            _step("S3", operation="reason", depends_on=["S1"]),
        ]
        payload["final_step_id"] = "S3"

        with self.assertRaisesRegex(SchemaValidationError, "unused steps: S2"):
            MultiHopPlan.from_dict(payload)

    def test_more_than_four_steps_are_rejected_even_with_large_limit(self):
        payload = _valid_plan()
        payload["steps"] = [
            _step("S1"),
            _step("S2", depends_on=["S1"]),
            _step("S3", depends_on=["S2"]),
            _step("S4", depends_on=["S3"]),
            _step("S5", operation="reason", depends_on=["S4"]),
        ]
        payload["final_step_id"] = "S5"

        with self.assertRaisesRegex(SchemaValidationError, "between 2 and 4"):
            MultiHopPlan.from_dict(payload, max_steps=99)

    def test_more_than_three_retrieval_steps_are_rejected(self):
        payload = {
            "strategy": "retrieve four independent branches",
            "steps": [
                _step("S1"),
                _step("S2", depends_on=["S1"]),
                _step("S3", depends_on=["S2"]),
                _step("S4", depends_on=["S3"]),
            ],
            "final_step_id": "S4",
        }

        with self.assertRaisesRegex(SchemaValidationError, "more than 3 retrieval"):
            MultiHopPlan.from_dict(payload)

    def test_reason_step_cannot_feed_a_later_retrieval(self):
        payload = {
            "strategy": "reason in the middle, then retrieve again",
            "steps": [
                _step("S1"),
                _step("S2", operation="reason", depends_on=["S1"]),
                _step("S3", depends_on=["S1", "S2"]),
            ],
            "final_step_id": "S3",
        }

        with self.assertRaisesRegex(SchemaValidationError, "terminal synthesis"):
            MultiHopPlan.from_dict(payload)

    def test_model_strings_remain_inert_data(self):
        payload = deepcopy(_valid_plan())
        malicious = "__import__('os').system('this-must-never-run')"
        payload["strategy"] = malicious
        payload["steps"][0]["goal"] = malicious

        with patch.object(os, "system") as system:
            plan = MultiHopPlan.from_dict(payload)

        system.assert_not_called()
        self.assertEqual(plan.strategy, malicious)
        self.assertEqual(plan.steps[0].goal, malicious)


class PlannerFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_plan_is_repaired_once(self):
        calls = []

        async def fake_chat_json(messages, **_kwargs):
            calls.append(messages)
            if len(calls) == 1:
                invalid = _valid_plan()
                invalid["steps"][1]["depends_on"] = ["S404"]
                return invalid
            return _valid_plan()

        result = await plan_question(
            "Was the issue fixed later?", chat_json_fn=fake_chat_json
        )

        self.assertTrue(result.ok)
        self.assertEqual(len(calls), 2)
        self.assertIn("校验错误", calls[1][-1]["content"])

    async def test_plan_over_effective_retrieval_budget_falls_back(self):
        three_retrieval_plan = {
            "strategy": "three dependent retrievals",
            "steps": [
                _step("S1"),
                _step("S2", depends_on=["S1"]),
                _step("S3", depends_on=["S2"]),
            ],
            "final_step_id": "S3",
        }

        async def fake_chat_json(*_args, **_kwargs):
            return three_retrieval_plan

        result = await plan_question(
            "Trace the issue through three meetings",
            max_retrievals=2,
            chat_json_fn=fake_chat_json,
        )

        self.assertFalse(result.ok)
        self.assertTrue(result.fallback_required)
        self.assertIn("retrieval budget", result.error)

    async def test_non_object_model_output_is_not_evaluated(self):
        malicious = "__import__('os').system('this-must-never-run')"

        async def fake_chat_json(*_args, **_kwargs):
            return malicious

        with patch.object(os, "system") as system:
            result = await plan_question(
                "Was the issue fixed later?", chat_json_fn=fake_chat_json
            )

        system.assert_not_called()
        self.assertTrue(result.fallback_required)
        self.assertFalse(result.ok)
        self.assertIsNone(result.plan)


if __name__ == "__main__":
    unittest.main()
