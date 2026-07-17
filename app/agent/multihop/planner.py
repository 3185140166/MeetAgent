# -*- coding: utf-8 -*-
"""Schema-validated DAG planner with one bounded repair for STRIDE-lite."""

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

from app.llm import client as llm_client

from .prompts import build_planner_messages
from .schemas import RETRIEVAL_OPERATIONS, MultiHopPlan, SchemaValidationError


JsonChat = Callable[..., Awaitable[Dict[str, Any]]]


@dataclass(frozen=True)
class PlanResult:
    """Safe planner output; a missing plan tells the dispatcher to fall back."""

    plan: Optional[MultiHopPlan]
    fallback_required: bool = False
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.plan is not None and not self.fallback_required


def plan_fallback(error: str) -> PlanResult:
    """Build a safe failure signal without retaining untrusted model output."""

    return PlanResult(
        plan=None,
        fallback_required=True,
        error=(error or "unknown planning error")[:500],
    )


async def plan_question(
    question: str,
    *,
    history: Optional[List[Dict[str, Any]]] = None,
    max_steps: int = 4,
    max_retrievals: int = 3,
    repair_attempts: int = 1,
    chat_json_fn: Optional[JsonChat] = None,
) -> PlanResult:
    """Generate and validate a plan, allowing at most one schema-repair call."""

    question = (question or "").strip()
    if not question:
        return plan_fallback("question cannot be empty")

    try:
        configured_max = int(max_steps)
        if configured_max < 2:
            raise ValueError("max_steps must be at least 2")
        effective_max = min(configured_max, 4)
        configured_retrievals = int(max_retrievals)
        if configured_retrievals < 2:
            raise ValueError("max_retrievals must be at least 2")
        effective_retrievals = min(configured_retrievals, 3)

        repair_limit = max(0, min(int(repair_attempts), 1))
        caller = chat_json_fn or llm_client.chat_json
    except (TypeError, ValueError) as exc:
        return plan_fallback(f"invalid planner configuration: {exc}")

    last_error = ""
    for attempt in range(repair_limit + 1):
        messages = build_planner_messages(
            question,
            history,
            max_steps=effective_max,
            max_retrievals=effective_retrievals,
        )
        if attempt and last_error:
            messages.append(
                {
                    "role": "user",
                    "content": (
                        "上一版计划未通过结构校验。请重新输出完整 JSON，"
                        "不要解释。校验错误：" + last_error[:300]
                    ),
                }
            )
        try:
            raw = await caller(messages, temperature=0.0)
            plan = MultiHopPlan.from_dict(raw, max_steps=effective_max)
            retrieval_count = sum(
                step.operation in RETRIEVAL_OPERATIONS
                for step in plan.steps
            )
            if retrieval_count > effective_retrievals:
                raise SchemaValidationError(
                    "plan exceeds the configured retrieval budget"
                )
            return PlanResult(plan=plan)
        except (SchemaValidationError, TypeError, ValueError) as exc:
            last_error = f"invalid multi-hop plan: {exc}"
        except Exception as exc:
            last_error = f"planner call failed: {type(exc).__name__}"

    return plan_fallback(last_error or "planner did not produce a valid plan")


__all__ = ["PlanResult", "plan_fallback", "plan_question"]
