# -*- coding: utf-8 -*-
"""Generate multi-search queries through the production Agent tool contract."""

from __future__ import annotations

import asyncio
import json


def _clean_queries(values, max_queries: int = 3) -> list[str]:
    queries: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        query = str(value or "").strip()
        if not query or query in seen:
            continue
        seen.add(query)
        queries.append(query)
        if len(queries) >= max_queries:
            break
    return queries


async def _request_agent_queries(question: str) -> list[str]:
    # Import these production modules here so single-query/offline runs do not
    # require LLM configuration.
    from app.agent.loop import SYSTEM_PROMPT
    from app.agent.tools import TOOLS
    from app.llm.client import chat_with_tools

    multi_search_tool = [
        tool for tool in TOOLS
        if tool.get("function", {}).get("name") == "multi_search_meetings"
    ]
    if not multi_search_tool:
        raise RuntimeError("Production multi_search_meetings tool schema is unavailable")

    response = await chat_with_tools(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {
                "role": "user",
                "content": (
                    "Call multi_search_meetings for the meeting question below. "
                    "Generate 2-3 semantically complementary query rewrites suitable for "
                    "retrieving meeting transcripts. Do not answer the question or "
                    "call any other tool.\n\n"
                    f"Question: {question}"
                ),
            },
        ],
        multi_search_tool,
    )
    tool_calls = response.get("message", {}).get("tool_calls") or []
    for call in tool_calls:
        function = call.get("function") or {}
        if function.get("name") != "multi_search_meetings":
            continue
        try:
            arguments = json.loads(function.get("arguments") or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError("Agent returned invalid multi_search_meetings arguments") from exc
        queries = _clean_queries(arguments.get("queries"))
        if queries:
            return queries

    raise RuntimeError("Agent did not call multi_search_meetings with usable queries")


def generate_multi_queries(question: str) -> list[str]:
    """Return the queries that the production Agent supplies to multi-search.

    This deliberately evaluates the Agent's first tool-selection turn rather
    than running the whole answer loop, whose later tools would contaminate a
    retrieval-only benchmark.
    """
    question = str(question or "").strip()
    if not question:
        raise ValueError("question must not be empty")
    return asyncio.run(_request_agent_queries(question))
