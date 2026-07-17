# -*- coding: utf-8 -*-
"""Typed contracts for the bounded STRIDE-lite meeting-QA executor.

The classes in this module are deliberately independent from the LLM client.
Only ``RouteDecision.from_dict`` and ``MultiHopPlan.from_dict`` accept model
output.  ``ExecutionScope`` has no model-output parser: it must be constructed
by the server and then passed unchanged through the execution path.
"""

from dataclasses import asdict, dataclass, field
from typing import Any, Dict, List, Optional, Set


VALID_ROUTES = frozenset({"react", "meeting_multihop"})
PLAN_OPERATIONS = frozenset(
    {"search_meetings", "query_meeting_records", "reason"}
)
RETRIEVAL_OPERATIONS = frozenset(
    {"search_meetings", "query_meeting_records"}
)
STEP_STATUSES = frozenset(
    {"pending", "running", "completed", "failed", "blocked", "skipped"}
)


class SchemaValidationError(ValueError):
    """Raised when untrusted route or plan JSON violates the contract."""


def _require_object(value: Any, name: str) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise SchemaValidationError(f"{name} must be a JSON object")
    return value


def _require_exact_keys(
    data: Dict[str, Any],
    *,
    allowed: Set[str],
    required: Set[str],
    name: str,
) -> None:
    missing = required - set(data)
    if missing:
        raise SchemaValidationError(
            f"{name} is missing fields: {', '.join(sorted(missing))}"
        )
    unknown = set(data) - allowed
    if unknown:
        raise SchemaValidationError(
            f"{name} contains unsupported fields: {', '.join(sorted(unknown))}"
        )


def _clean_text(value: Any, name: str, *, max_length: int = 1000) -> str:
    if not isinstance(value, str):
        raise SchemaValidationError(f"{name} must be a string")
    value = value.strip()
    if not value:
        raise SchemaValidationError(f"{name} cannot be empty")
    if len(value) > max_length:
        raise SchemaValidationError(f"{name} is too long")
    return value


@dataclass(frozen=True)
class RouteDecision:
    """A conservative choice between the existing Agent and STRIDE-lite."""

    route: str
    confidence: float
    reason: str

    def __post_init__(self) -> None:
        if self.route not in VALID_ROUTES:
            raise SchemaValidationError(
                f"route must be one of: {', '.join(sorted(VALID_ROUTES))}"
            )
        if isinstance(self.confidence, bool) or not isinstance(
            self.confidence, (int, float)
        ):
            raise SchemaValidationError("confidence must be a number")
        if not 0.0 <= float(self.confidence) <= 1.0:
            raise SchemaValidationError("confidence must be between 0 and 1")
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise SchemaValidationError("reason cannot be empty")

    @classmethod
    def from_dict(cls, value: Any) -> "RouteDecision":
        data = _require_object(value, "route decision")
        _require_exact_keys(
            data,
            allowed={"route", "confidence", "reason"},
            required={"route", "confidence", "reason"},
            name="route decision",
        )
        raw_confidence = data["confidence"]
        if isinstance(raw_confidence, bool) or not isinstance(
            raw_confidence, (int, float)
        ):
            raise SchemaValidationError("confidence must be a number")
        return cls(
            route=_clean_text(data["route"], "route", max_length=40),
            confidence=float(raw_confidence),
            reason=_clean_text(data["reason"], "reason", max_length=500),
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PlanStep:
    """One bounded DAG node produced by the planner."""

    step_id: str
    goal: str
    operation: str
    depends_on: List[str] = field(default_factory=list)
    evidence_requirement: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.step_id, str) or not self.step_id.strip():
            raise SchemaValidationError("step_id cannot be empty")
        if not isinstance(self.goal, str) or not self.goal.strip():
            raise SchemaValidationError("goal cannot be empty")
        if self.operation not in PLAN_OPERATIONS:
            raise SchemaValidationError(
                "operation must be one of: "
                + ", ".join(sorted(PLAN_OPERATIONS))
            )
        if not isinstance(self.depends_on, list) or not all(
            isinstance(item, str) and item.strip()
            for item in self.depends_on
        ):
            raise SchemaValidationError("depends_on must be a list of step IDs")
        if len(self.depends_on) != len(set(self.depends_on)):
            raise SchemaValidationError("depends_on cannot contain duplicates")
        if (
            not isinstance(self.evidence_requirement, str)
            or not self.evidence_requirement.strip()
        ):
            raise SchemaValidationError("evidence_requirement cannot be empty")

    @classmethod
    def from_dict(cls, value: Any) -> "PlanStep":
        data = _require_object(value, "plan step")
        _require_exact_keys(
            data,
            allowed={
                "step_id",
                "goal",
                "operation",
                "depends_on",
                "evidence_requirement",
            },
            required={
                "step_id",
                "goal",
                "operation",
                "depends_on",
                "evidence_requirement",
            },
            name="plan step",
        )
        depends_on = data["depends_on"]
        if not isinstance(depends_on, list) or not all(
            isinstance(item, str) and item.strip() for item in depends_on
        ):
            raise SchemaValidationError("depends_on must be a list of step IDs")
        cleaned_dependencies = [item.strip() for item in depends_on]
        if len(cleaned_dependencies) != len(set(cleaned_dependencies)):
            raise SchemaValidationError("depends_on cannot contain duplicates")

        operation = _clean_text(
            data["operation"], "operation", max_length=50
        )
        if operation not in PLAN_OPERATIONS:
            raise SchemaValidationError(
                "operation must be one of: "
                + ", ".join(sorted(PLAN_OPERATIONS))
            )

        return cls(
            step_id=_clean_text(data["step_id"], "step_id", max_length=40),
            goal=_clean_text(data["goal"], "goal", max_length=500),
            operation=operation,
            depends_on=cleaned_dependencies,
            evidence_requirement=_clean_text(
                data["evidence_requirement"],
                "evidence_requirement",
                max_length=500,
            ),
        )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class MultiHopPlan:
    """A validated, acyclic meeting-QA plan containing two to four steps."""

    strategy: str
    steps: List[PlanStep]
    final_step_id: str

    def __post_init__(self) -> None:
        if not isinstance(self.strategy, str) or not self.strategy.strip():
            raise SchemaValidationError("strategy cannot be empty")
        if not isinstance(self.steps, list) or not 2 <= len(self.steps) <= 4:
            raise SchemaValidationError("plan must contain between 2 and 4 steps")
        if not all(isinstance(step, PlanStep) for step in self.steps):
            raise SchemaValidationError("steps must contain PlanStep objects")
        step_ids = [step.step_id for step in self.steps]
        if len(step_ids) != len(set(step_ids)):
            raise SchemaValidationError("step_id values must be unique")
        known_ids = set(step_ids)
        for step in self.steps:
            if step.operation == "reason" and not step.depends_on:
                raise SchemaValidationError(
                    f"reason step {step.step_id} must depend on grounded evidence"
                )
            if step.step_id in step.depends_on:
                raise SchemaValidationError(
                    f"step {step.step_id} cannot depend on itself"
                )
            unknown = set(step.depends_on) - known_ids
            if unknown:
                raise SchemaValidationError(
                    f"step {step.step_id} has unknown dependencies: "
                    + ", ".join(sorted(unknown))
                )
        _validate_acyclic(self.steps)
        retrieval_steps = [
            step for step in self.steps
            if step.operation in RETRIEVAL_OPERATIONS
        ]
        if len(retrieval_steps) < 2:
            raise SchemaValidationError(
                "multi-hop plan must contain at least 2 retrieval steps"
            )
        if len(retrieval_steps) > 3:
            raise SchemaValidationError(
                "plan cannot contain more than 3 retrieval steps"
            )
        retrieval_ids = {step.step_id for step in retrieval_steps}
        if not any(
            set(step.depends_on) & retrieval_ids
            for step in retrieval_steps
        ):
            raise SchemaValidationError(
                "at least one retrieval step must depend on an earlier retrieval step"
            )
        if self.final_step_id not in known_ids:
            raise SchemaValidationError("final_step_id must reference a plan step")
        non_terminal_reason_steps = [
            step.step_id
            for step in self.steps
            if step.operation == "reason" and step.step_id != self.final_step_id
        ]
        if non_terminal_reason_steps:
            raise SchemaValidationError(
                "reason is a terminal synthesis operation; non-final reason steps: "
                + ", ".join(sorted(non_terminal_reason_steps))
            )
        relevant_ids: Set[str] = set()

        def collect(step_id: str) -> None:
            if step_id in relevant_ids:
                return
            relevant_ids.add(step_id)
            current = next(step for step in self.steps if step.step_id == step_id)
            for dependency in current.depends_on:
                collect(dependency)

        collect(self.final_step_id)
        unused = known_ids - relevant_ids
        if unused:
            raise SchemaValidationError(
                "every plan step must contribute to final_step_id; unused steps: "
                + ", ".join(sorted(unused))
            )

    @classmethod
    def from_dict(
        cls,
        value: Any,
        *,
        max_steps: int = 4,
        min_steps: int = 2,
    ) -> "MultiHopPlan":
        if isinstance(max_steps, bool) or not isinstance(max_steps, int):
            raise SchemaValidationError("max_steps must be an integer")
        max_steps = min(max_steps, 4)
        if max_steps < min_steps or min_steps < 2:
            raise SchemaValidationError("step limits must allow 2 to 4 steps")
        data = _require_object(value, "multi-hop plan")
        _require_exact_keys(
            data,
            allowed={"strategy", "steps", "final_step_id"},
            required={"strategy", "steps", "final_step_id"},
            name="multi-hop plan",
        )
        raw_steps = data["steps"]
        if not isinstance(raw_steps, list):
            raise SchemaValidationError("steps must be a list")
        if not min_steps <= len(raw_steps) <= max_steps:
            raise SchemaValidationError(
                f"plan must contain between {min_steps} and {max_steps} steps"
            )

        steps = [PlanStep.from_dict(item) for item in raw_steps]
        step_ids = [step.step_id for step in steps]
        if len(step_ids) != len(set(step_ids)):
            raise SchemaValidationError("step_id values must be unique")

        known_ids = set(step_ids)
        for step in steps:
            if step.step_id in step.depends_on:
                raise SchemaValidationError(
                    f"step {step.step_id} cannot depend on itself"
                )
            unknown = set(step.depends_on) - known_ids
            if unknown:
                raise SchemaValidationError(
                    f"step {step.step_id} has unknown dependencies: "
                    + ", ".join(sorted(unknown))
                )

        _validate_acyclic(steps)
        retrieval_steps = [
            step for step in steps
            if step.operation in RETRIEVAL_OPERATIONS
        ]
        if len(retrieval_steps) < 2:
            raise SchemaValidationError(
                "multi-hop plan must contain at least 2 retrieval steps"
            )

        final_step_id = _clean_text(
            data["final_step_id"], "final_step_id", max_length=40
        )
        if final_step_id not in known_ids:
            raise SchemaValidationError("final_step_id must reference a plan step")

        return cls(
            strategy=_clean_text(
                data["strategy"], "strategy", max_length=1000
            ),
            steps=steps,
            final_step_id=final_step_id,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "strategy": self.strategy,
            "steps": [step.to_dict() for step in self.steps],
            "final_step_id": self.final_step_id,
        }

    def step(self, step_id: str) -> Optional[PlanStep]:
        return next(
            (step for step in self.steps if step.step_id == step_id), None
        )


def _validate_acyclic(steps: List[PlanStep]) -> None:
    dependencies = {step.step_id: step.depends_on for step in steps}
    visiting: Set[str] = set()
    visited: Set[str] = set()

    def visit(step_id: str) -> None:
        if step_id in visiting:
            raise SchemaValidationError("plan dependencies must form a DAG")
        if step_id in visited:
            return
        visiting.add(step_id)
        for dependency in dependencies[step_id]:
            visit(dependency)
        visiting.remove(step_id)
        visited.add(step_id)

    for step_id in dependencies:
        visit(step_id)


@dataclass
class Fact:
    """An ephemeral, source-grounded fact produced during one execution."""

    fact_id: str
    step_id: str
    content: str
    source_ids: List[str]
    meeting_time: str = ""
    status: str = ""
    negated: bool = False
    conflicts_with: List[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.fact_id.strip() or not self.step_id.strip():
            raise SchemaValidationError("fact_id and step_id cannot be empty")
        if not self.content.strip():
            raise SchemaValidationError("fact content cannot be empty")
        if not self.source_ids or not all(
            isinstance(source_id, str) and source_id.strip()
            for source_id in self.source_ids
        ):
            raise SchemaValidationError(
                "every fact must reference at least one source"
            )

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ExecutionScope:
    """Server-owned authorization scope; never parsed from LLM output."""

    user_id: Optional[str] = None
    session_id: Optional[str] = None

    def __post_init__(self) -> None:
        for name, value in (
            ("user_id", self.user_id),
            ("session_id", self.session_id),
        ):
            if value is not None and (
                not isinstance(value, str) or not value.strip()
            ):
                raise SchemaValidationError(
                    f"{name} must be a non-empty string or None"
                )


@dataclass
class MultiHopState:
    """Mutable execution state kept only for the current request."""

    plan: MultiHopPlan
    scope: ExecutionScope
    step_status: Dict[str, str] = field(default_factory=dict)
    facts: List[Fact] = field(default_factory=list)
    queries_by_step: Dict[str, List[str]] = field(default_factory=dict)
    failure_log: List[Dict[str, Any]] = field(default_factory=list)
    retrieval_count: int = 0
    rewrite_count: int = 0
    stop_reason: str = ""

    def __post_init__(self) -> None:
        known_ids = {step.step_id for step in self.plan.steps}
        if not self.step_status:
            self.step_status = {
                step.step_id: "pending" for step in self.plan.steps
            }
        if set(self.step_status) != known_ids:
            raise SchemaValidationError(
                "step_status must contain every and only the plan step IDs"
            )
        invalid = set(self.step_status.values()) - STEP_STATUSES
        if invalid:
            raise SchemaValidationError(
                "invalid step status: " + ", ".join(sorted(invalid))
            )

    @property
    def solved_step_ids(self) -> List[str]:
        return [
            step.step_id
            for step in self.plan.steps
            if self.step_status.get(step.step_id) == "completed"
        ]

    @property
    def pending_step_ids(self) -> List[str]:
        return [
            step.step_id
            for step in self.plan.steps
            if self.step_status.get(step.step_id) == "pending"
        ]

    def facts_for_step(self, step_id: str) -> List[Fact]:
        return [fact for fact in self.facts if fact.step_id == step_id]

    def ready_steps(self) -> List[PlanStep]:
        completed = set(self.solved_step_ids)
        return [
            step
            for step in self.plan.steps
            if self.step_status.get(step.step_id) == "pending"
            and set(step.depends_on).issubset(completed)
        ]
