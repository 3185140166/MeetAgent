# -*- coding: utf-8 -*-
"""Bounded, dependency-aware meeting QA contracts and entry points."""

from .planner import PlanResult, plan_question
from .router import RouteResult, route_question
from .schemas import (
    PLAN_OPERATIONS,
    RETRIEVAL_OPERATIONS,
    VALID_ROUTES,
    ExecutionScope,
    Fact,
    MultiHopPlan,
    MultiHopState,
    PlanStep,
    RouteDecision,
    SchemaValidationError,
)

__all__ = [
    "ExecutionScope",
    "Fact",
    "MultiHopPlan",
    "MultiHopState",
    "PLAN_OPERATIONS",
    "PlanResult",
    "PlanStep",
    "RETRIEVAL_OPERATIONS",
    "RouteDecision",
    "RouteResult",
    "SchemaValidationError",
    "VALID_ROUTES",
    "plan_question",
    "route_question",
]
