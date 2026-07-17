# -*- coding: utf-8 -*-
"""Feature-gated dispatch between the existing ReAct loop and STRIDE-lite."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Optional

from app import config
from app.agent.loop import run_agent, run_agent_stream
from app.agent.multihop.controller import run_multihop_agent
from app.agent.multihop.planner import PlanResult, plan_question
from app.agent.multihop.router import RouteResult, route_question
from app.agent.multihop.schemas import ExecutionScope, MultiHopPlan, RouteDecision


_FORCE_MODES = {None, "auto", "react", "meeting_multihop"}


@dataclass(frozen=True)
class DispatchPreparation:
    use_multihop: bool
    route: RouteDecision
    plan: Optional[MultiHopPlan] = None
    fallback_reason: str = ""

    def trace(self) -> dict[str, Any]:
        value: dict[str, Any] = {
            "route": self.route.to_dict(),
            "selected_mode": "stride_lite" if self.use_multihop else "react",
        }
        if self.plan is not None:
            value["plan"] = self.plan.to_dict()
        if self.fallback_reason:
            value["fallback_reason"] = self.fallback_reason[:500]
        return value


def _react_preparation(reason: str, *, confidence: float = 1.0) -> DispatchPreparation:
    return DispatchPreparation(
        use_multihop=False,
        route=RouteDecision(route="react", confidence=confidence, reason=reason),
        fallback_reason="",
    )


async def _prepare_dispatch(
    question: str,
    *,
    user_id: Optional[str],
    history: Optional[list[dict[str, Any]]],
    force_mode: Optional[str] = None,
) -> DispatchPreparation:
    if force_mode not in _FORCE_MODES:
        raise ValueError("force_mode must be auto, react, meeting_multihop, or None")

    if force_mode == "react":
        return _react_preparation("调用方强制使用现有 ReAct 路径。")
    if force_mode not in {"meeting_multihop"} and not config.MULTIHOP_ENABLED:
        return _react_preparation("STRIDE-lite Feature Flag 当前关闭。")
    if not str(user_id or "").strip():
        return DispatchPreparation(
            use_multihop=False,
            route=RouteDecision(
                route="react",
                confidence=1.0,
                reason="缺少服务端用户范围，不启用会议多跳检索。",
            ),
            fallback_reason="missing_execution_scope",
        )

    if force_mode == "meeting_multihop":
        route_result = RouteResult(
            decision=RouteDecision(
                route="meeting_multihop",
                confidence=1.0,
                reason="调用方仅为离线评测强制启用会议多跳路径。",
            )
        )
    else:
        route_result = await route_question(
            question,
            history=history,
            min_confidence=config.MULTIHOP_ROUTE_MIN_CONFIDENCE,
        )

    if not route_result.use_multihop:
        return DispatchPreparation(
            use_multihop=False,
            route=route_result.decision,
            fallback_reason=route_result.error if route_result.fallback_required else "",
        )

    plan_result: PlanResult = await plan_question(
        question,
        history=history,
        max_steps=config.MULTIHOP_MAX_STEPS,
        max_retrievals=config.MULTIHOP_MAX_RETRIEVALS,
    )
    if not plan_result.ok:
        return DispatchPreparation(
            use_multihop=False,
            route=route_result.decision,
            fallback_reason=plan_result.error or "planner_unavailable",
        )
    return DispatchPreparation(
        use_multihop=True,
        route=route_result.decision,
        plan=plan_result.plan,
    )


async def _run_react(
    question: str,
    *,
    user_id: Optional[str],
    history: Optional[list],
    memory_context: Optional[dict],
    max_turns: int,
    preparation: DispatchPreparation,
) -> dict:
    result = await run_agent(
        question,
        user_id=user_id,
        history=history,
        memory_context=memory_context,
        max_turns=max_turns,
    )
    result["execution_mode"] = "react"
    result["execution_trace"] = preparation.trace()
    return result


async def run_agent_auto(
    question: str,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
    history: Optional[list] = None,
    memory_context: Optional[dict] = None,
    max_turns: int = 10,
    *,
    force_mode: Optional[str] = None,
) -> dict:
    """Run the bounded multi-hop path only when the conservative gate accepts it."""

    preparation = await _prepare_dispatch(
        question,
        user_id=user_id,
        history=history,
        force_mode=force_mode,
    )
    if not preparation.use_multihop or preparation.plan is None:
        return await _run_react(
            question,
            user_id=user_id,
            history=history,
            memory_context=memory_context,
            max_turns=max_turns,
            preparation=preparation,
        )

    try:
        result = await run_multihop_agent(
            question,
            preparation.plan,
            ExecutionScope(user_id=str(user_id).strip(), session_id=session_id),
            history=history,
            max_steps=config.MULTIHOP_MAX_STEPS,
            max_retrievals=config.MULTIHOP_MAX_RETRIEVALS,
            max_retries=config.MULTIHOP_MAX_RETRIES,
        )
    except Exception as exc:
        fallback = DispatchPreparation(
            use_multihop=False,
            route=preparation.route,
            plan=preparation.plan,
            fallback_reason=f"controller_failed:{type(exc).__name__}",
        )
        return await _run_react(
            question,
            user_id=user_id,
            history=history,
            memory_context=memory_context,
            max_turns=max_turns,
            preparation=fallback,
        )

    result["execution_mode"] = "stride_lite"
    trace = result.setdefault("execution_trace", {})
    trace["route"] = preparation.route.to_dict()
    return result


async def run_agent_stream_auto(
    question: str,
    user_id: Optional[str] = None,
    session_id: Optional[str] = None,
    history: Optional[list] = None,
    memory_context: Optional[dict] = None,
    max_turns: int = 10,
    *,
    force_mode: Optional[str] = None,
):
    """Preserve the existing SSE event contract for both execution paths."""

    preparation = await _prepare_dispatch(
        question,
        user_id=user_id,
        history=history,
        force_mode=force_mode,
    )
    if not preparation.use_multihop or preparation.plan is None:
        async for event in run_agent_stream(
            question,
            user_id=user_id,
            history=history,
            memory_context=memory_context,
            max_turns=max_turns,
        ):
            if event.get("type") == "done":
                event["execution_mode"] = "react"
                event["execution_trace"] = preparation.trace()
            yield event
        return

    controller_task: Optional[asyncio.Task] = None
    queue_task: Optional[asyncio.Task] = None
    try:
        event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        emitted_tool_events = False

        async def emit_event(event: dict[str, Any]) -> None:
            await event_queue.put(dict(event))

        controller_task = asyncio.create_task(
            run_multihop_agent(
                question,
                preparation.plan,
                ExecutionScope(user_id=str(user_id).strip(), session_id=session_id),
                history=history,
                max_steps=config.MULTIHOP_MAX_STEPS,
                max_retrievals=config.MULTIHOP_MAX_RETRIEVALS,
                max_retries=config.MULTIHOP_MAX_RETRIES,
                event_callback=emit_event,
            )
        )
        while not controller_task.done() or not event_queue.empty():
            queue_task = asyncio.create_task(event_queue.get())
            done, _pending = await asyncio.wait(
                {controller_task, queue_task},
                timeout=15.0,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if queue_task in done:
                event = queue_task.result()
                queue_task = None
                if event.get("type") in {"tool_start", "tool_done"}:
                    emitted_tool_events = True
                yield event
                continue

            queue_task.cancel()
            await asyncio.gather(queue_task, return_exceptions=True)
            queue_task = None
            if not done:
                yield {
                    "type": "progress",
                    "stage": "meeting_multihop",
                    "status": "running",
                }
        result = await controller_task
    except asyncio.CancelledError:
        if queue_task is not None and not queue_task.done():
            queue_task.cancel()
            await asyncio.gather(queue_task, return_exceptions=True)
        if controller_task is not None and not controller_task.done():
            controller_task.cancel()
            await asyncio.gather(controller_task, return_exceptions=True)
        raise
    except Exception:
        async for event in run_agent_stream(
            question,
            user_id=user_id,
            history=history,
            memory_context=memory_context,
            max_turns=max_turns,
        ):
            if event.get("type") == "done":
                event["execution_mode"] = "react"
                event["execution_trace"] = DispatchPreparation(
                    use_multihop=False,
                    route=preparation.route,
                    plan=preparation.plan,
                    fallback_reason="controller_failed",
                ).trace()
            yield event
        return

    if not emitted_tool_events:
        # Compatibility for injected/offline controllers that do not implement
        # progress callbacks yet. Production controller events are emitted live.
        for call in result.get("tool_calls_log", []):
            yield {
                "type": "tool_start",
                "tool": call.get("tool", ""),
                "arguments": call.get("arguments") or {},
                "step_id": call.get("step_id"),
            }
            yield {
                "type": "tool_done",
                "tool": call.get("tool", ""),
                "preview": call.get("result_preview", ""),
                "failed": bool(call.get("failed", False)),
                "status": call.get("status", "done"),
                "step_id": call.get("step_id"),
            }

    answer = str(result.get("answer") or "")
    for start in range(0, len(answer), 80):
        yield {"type": "token", "content": answer[start : start + 80]}
    trace = result.get("execution_trace") or {}
    trace["route"] = preparation.route.to_dict()
    yield {
        "type": "done",
        "tool_calls_log": result.get("tool_calls_log", []),
        "sources": result.get("sources", []),
        "verification": result.get("verification"),
        "execution_mode": "stride_lite",
        "execution_trace": trace,
    }


__all__ = ["run_agent_auto", "run_agent_stream_auto"]
