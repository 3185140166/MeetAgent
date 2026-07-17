# -*- coding: utf-8 -*-
"""Conservative router for opting into STRIDE-lite meeting QA."""

from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional

from app.llm import client as llm_client

from .prompts import build_router_messages
from .schemas import RouteDecision, SchemaValidationError


JsonChat = Callable[..., Awaitable[Dict[str, Any]]]


@dataclass(frozen=True)
class RouteResult:
    """Safe router output consumed by the dispatcher.

    ``fallback_required`` distinguishes an infrastructure/schema failure from a
    normal decision to use the existing ReAct path.
    """

    decision: RouteDecision
    fallback_required: bool = False
    error: str = ""

    @property
    def use_multihop(self) -> bool:
        return (
            not self.fallback_required
            and self.decision.route == "meeting_multihop"
        )


def react_fallback(error: str) -> RouteResult:
    """Return a fail-closed signal without exposing raw model output."""

    return RouteResult(
        decision=RouteDecision(
            route="react",
            confidence=0.0,
            reason="多跳路由不可用，安全回退现有 Agent。",
        ),
        fallback_required=True,
        error=(error or "unknown routing error")[:500],
    )


async def route_question(
    question: str,
    *,
    history: Optional[List[Dict[str, Any]]] = None,
    min_confidence: float = 0.75,
    chat_json_fn: Optional[JsonChat] = None,
) -> RouteResult:
    """Route once using JSON output and strict schema validation.

    Low-confidence multi-hop classifications are conservatively converted to a
    normal ReAct decision.  Exceptions never escape into the main Agent path.
    """

    question = (question or "").strip()
    if not question:
        return react_fallback("question cannot be empty")

    try:
        threshold = float(min_confidence)
        if not 0.0 <= threshold <= 1.0:
            raise ValueError("min_confidence must be between 0 and 1")

        caller = chat_json_fn or llm_client.chat_json
        raw = await caller(
            build_router_messages(question, history), temperature=0.0
        )
        decision = RouteDecision.from_dict(raw)
    except (SchemaValidationError, TypeError, ValueError) as exc:
        return react_fallback(f"invalid route decision: {exc}")
    except Exception as exc:
        return react_fallback(f"router call failed: {type(exc).__name__}")

    if (
        decision.route == "meeting_multihop"
        and decision.confidence < threshold
    ):
        decision = RouteDecision(
            route="react",
            confidence=decision.confidence,
            reason=(
                "多跳置信度低于启用阈值，使用现有 Agent："
                + decision.reason
            ),
        )
    return RouteResult(decision=decision)


__all__ = ["RouteResult", "react_fallback", "route_question"]
