# -*- coding: utf-8 -*-
"""Scoped retrieval primitives for the STRIDE-lite execution path.

The planner is intentionally kept outside the trust boundary.  It may choose a
tool and suggest ordinary query arguments, but the authenticated ``user_id`` is
always taken from ``ExecutionScope`` by this module.
"""

from __future__ import annotations

import copy
import re
from dataclasses import dataclass, replace
from typing import Any, Callable, Mapping, Optional

from app.agent.multihop.schemas import ExecutionScope
from app.agent.tools import execute_tool_structured
from app.agent.types import Source, ToolResult


ALLOWED_TOOLS = frozenset({"search_meetings", "query_meeting_records"})

_SEARCH_ARGUMENTS = frozenset({"query"})
_RECORD_ARGUMENTS = frozenset(
    {
        "record_type",
        "keyword",
        "topic",
        "note_id",
        "start",
        "end",
        "limit",
        "chunk_limit",
    }
)
_RECORD_TYPES = frozenset(
    {
        "meetings",
        "meeting_detail",
        "summaries",
        "action_items",
        "decisions",
        "risks",
        "chunks",
        "topic_history",
        "weekly_report",
    }
)
_SCOPE_ARGUMENTS = frozenset(
    {
        "user_id",
        "owner_id",
        "tenant_id",
        "workspace_id",
        "execution_scope",
        "scope",
    }
)


class RetrievalPolicyError(ValueError):
    """Raised when an untrusted plan requests an unsafe retrieval call."""


@dataclass(frozen=True)
class RegisteredToolResult:
    """A tool result after source IDs have been registered globally."""

    result: ToolResult
    source_ids: tuple[str, ...]
    arguments: dict[str, Any]


def _value(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, Mapping):
        return value.get(name, default)
    return getattr(value, name, default)


def scope_user_id(scope: Any) -> str:
    """Return the server-injected user id, failing closed when it is absent."""

    if not isinstance(scope, ExecutionScope):
        raise RetrievalPolicyError("scope must be a server-constructed ExecutionScope")
    user_id = str(_value(scope, "user_id", "") or "").strip()
    if not user_id:
        raise RetrievalPolicyError("meeting retrieval requires a non-empty execution scope user_id")
    return user_id


def sanitize_tool_arguments(tool_name: str, arguments: Optional[Mapping[str, Any]]) -> dict[str, Any]:
    """Copy and whitelist planner arguments without accepting identity fields."""

    if tool_name not in ALLOWED_TOOLS:
        raise RetrievalPolicyError(f"tool is not allowed in multi-hop meeting QA: {tool_name}")
    raw = dict(arguments or {})
    # Check case-insensitively so variants such as USER_ID cannot cross the
    # planner/tool trust boundary either.
    raw = {key: value for key, value in raw.items() if str(key).lower() not in _SCOPE_ARGUMENTS}

    allowed = _SEARCH_ARGUMENTS if tool_name == "search_meetings" else _RECORD_ARGUMENTS
    cleaned = {str(key): copy.deepcopy(value) for key, value in raw.items() if str(key) in allowed}

    if tool_name == "search_meetings":
        query = str(cleaned.get("query") or "").strip()
        if not query:
            raise RetrievalPolicyError("search_meetings requires a non-empty query")
        cleaned["query"] = query[:1200]
        return cleaned

    record_type = str(cleaned.get("record_type") or "").strip()
    if not record_type:
        raise RetrievalPolicyError("query_meeting_records requires record_type")
    if record_type not in _RECORD_TYPES:
        raise RetrievalPolicyError(
            f"query_meeting_records record_type is not allowed: {record_type}"
        )
    cleaned["record_type"] = record_type
    for key in ("keyword", "topic", "note_id", "start", "end"):
        if key in cleaned and cleaned[key] is not None:
            cleaned[key] = str(cleaned[key]).strip()[:1200]
    return cleaned


def execute_scoped_tool(
    tool_name: str,
    arguments: Optional[Mapping[str, Any]],
    scope: Any,
    *,
    tool_executor: Callable[[str, dict, Optional[str]], ToolResult] = execute_tool_structured,
) -> ToolResult:
    """Execute one whitelisted tool call with an immutable server scope.

    ``user_id`` is never read from ``arguments``.  Missing scope fails before
    the database/search implementation is invoked, avoiding an accidental
    unscoped query.
    """

    user_id = scope_user_id(scope)
    cleaned = sanitize_tool_arguments(tool_name, arguments)
    try:
        result = tool_executor(tool_name, cleaned, user_id)
    except Exception as exc:
        return ToolResult(
            ok=False,
            tool=tool_name,
            text_for_llm=f"会议检索失败：{type(exc).__name__}",
            error=f"{type(exc).__name__}: tool execution failed",
        )
    if not isinstance(result, ToolResult):
        return ToolResult(
            ok=False,
            tool=tool_name,
            text_for_llm="会议检索返回了无效结果。",
            error="tool executor did not return ToolResult",
        )
    return result


def build_step_query(
    objective: str,
    dependency_facts: list[Any],
    *,
    max_facts: int = 6,
    max_chars: int = 400,
) -> str:
    """Build one focused query from a goal and already grounded facts.

    This is dependency-aware query construction, not synonym-based Multi-Query.
    Only facts that already carry source IDs are included.
    """

    goal = str(objective or "").strip()
    grounded: list[str] = []
    for fact in dependency_facts:
        content = str(_value(fact, "content", "") or "").strip()
        source_ids = _value(fact, "source_ids", []) or []
        if content and source_ids:
            grounded.append(content)
        if len(grounded) >= max_facts:
            break
    if not grounded:
        return goal[:max_chars]
    context = "；".join(grounded)
    prefix = goal[: min(len(goal), 240)]
    separator = "\n已确认的前序事实："
    remaining = max(max_chars - len(prefix) - len(separator), 0)
    return f"{prefix}{separator}{context[:remaining]}"[:max_chars]


def _source_key(source: Source) -> tuple[Any, ...]:
    if source.chunk_id:
        return ("chunk", source.chunk_id)
    if source.note_id and source.quote:
        return ("note_quote", source.note_id, source.quote)
    return (
        "fallback",
        source.meeting_title,
        source.create_time,
        source.speaker,
        source.quote,
    )


def _replace_source_markers(text: str, id_map: Mapping[str, str]) -> str:
    if not text or not id_map:
        return text
    pattern = re.compile(r"\[(" + "|".join(re.escape(key) for key in sorted(id_map, key=len, reverse=True)) + r")\]")
    return pattern.sub(lambda match: f"[{id_map[match.group(1)]}]", text)


class SourceRegistry:
    """Deduplicate sources across hops and assign stable answer-level IDs."""

    def __init__(self) -> None:
        self._sources: list[Source] = []
        self._by_key: dict[tuple[Any, ...], Source] = {}

    @property
    def sources(self) -> list[Source]:
        return list(self._sources)

    def as_dicts(self) -> list[dict[str, Any]]:
        return [source.to_dict() for source in self._sources]

    def register(
        self,
        result: ToolResult,
        arguments: Optional[Mapping[str, Any]] = None,
    ) -> RegisteredToolResult:
        id_map: dict[str, str] = {}
        registered_ids: list[str] = []
        result_sources: list[Source] = []

        for original in result.sources or []:
            if not isinstance(original, Source):
                continue
            source = replace(original)
            old_id = str(source.source_id or "").strip()
            key = _source_key(source)
            existing = self._by_key.get(key)
            if existing is None:
                source.source_id = f"S{len(self._sources) + 1}"
                self._sources.append(source)
                self._by_key[key] = source
                existing = source
            if old_id:
                id_map[old_id] = existing.source_id
            if existing.source_id not in registered_ids:
                registered_ids.append(existing.source_id)
            # Keep every source available to the fact extractor, including a
            # source deduplicated against a previous hop.
            result_sources.append(replace(existing))

        normalized = ToolResult(
            ok=result.ok,
            tool=result.tool,
            text_for_llm=_replace_source_markers(result.text_for_llm, id_map),
            data=result.data,
            sources=result_sources,
            error=result.error,
        )
        return RegisteredToolResult(
            result=normalized,
            source_ids=tuple(registered_ids),
            arguments=dict(arguments or {}),
        )
