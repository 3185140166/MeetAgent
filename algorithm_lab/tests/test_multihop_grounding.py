# -*- coding: utf-8 -*-
from __future__ import annotations

import os
import unittest
from unittest.mock import AsyncMock, patch

from app.agent.multihop.grounding import extract_grounded_facts
from app.agent.multihop.retrieval import RegisteredToolResult, SourceRegistry
from app.agent.multihop.schemas import PlanStep
from app.agent.types import Source, ToolResult


def _step() -> PlanStep:
    return PlanStep.from_dict(
        {
            "step_id": "S1",
            "goal": "find the latest status of the API field issue",
            "operation": "search_meetings",
            "depends_on": [],
            "evidence_requirement": "a directly supporting meeting excerpt",
        }
    )


def _source(source_id: str, *, create_time: str = "2026-07-01 09:00:00") -> Source:
    return Source(
        source_id=source_id,
        note_id=f"note-{source_id}",
        chunk_id=f"chunk-{source_id}",
        meeting_title="API review",
        create_time=create_time,
        speaker="Alice",
        quote="The field issue has been fixed and verified.",
    )


def _retrieval(*sources: Source) -> RegisteredToolResult:
    result = ToolResult(
        ok=True,
        tool="search_meetings",
        text_for_llm="meeting evidence",
        sources=list(sources),
    )
    return RegisteredToolResult(
        result=result,
        source_ids=tuple(source.source_id for source in sources),
        arguments={"query": "API field status"},
    )


class FactGroundingTests(unittest.IsolatedAsyncioTestCase):
    def test_source_registry_deduplicates_and_remaps_ids_across_hops(self):
        registry = SourceRegistry()
        first_source = _source("local-1")
        second_source = _source("local-9")
        second_source.note_id = first_source.note_id
        second_source.chunk_id = first_source.chunk_id

        first = registry.register(
            ToolResult(
                ok=True,
                tool="search_meetings",
                text_for_llm="[local-1] first",
                sources=[first_source],
            )
        )
        second = registry.register(
            ToolResult(
                ok=True,
                tool="search_meetings",
                text_for_llm="[local-9] second",
                sources=[second_source],
            )
        )

        self.assertEqual(first.source_ids, ("S1",))
        self.assertEqual(second.source_ids, ("S1",))
        self.assertEqual(len(registry.sources), 1)
        self.assertIn("[S1]", second.result.text_for_llm)

    async def test_fact_keeps_only_ids_from_current_tool_result(self):
        extractor = AsyncMock(
            return_value={
                "facts": [
                    {
                        "content": "The field issue has been fixed and verified.",
                        "source_ids": ["S2", "S1", "S2"],
                        "status": "resolved",
                        "negated": False,
                    }
                ]
            }
        )

        grounded = await extract_grounded_facts(
            _step(),
            _retrieval(_source("S2", create_time="2026-07-15 10:30:00")),
            extractor=extractor,
        )

        self.assertEqual(len(grounded.facts), 1)
        self.assertEqual(grounded.facts[0].source_ids, ["S2"])
        self.assertEqual(grounded.facts[0].meeting_time, "2026-07-15 10:30:00")
        self.assertEqual(grounded.facts[0].step_id, "S1")

    async def test_fact_content_must_be_a_verbatim_source_excerpt(self):
        extractor = AsyncMock(
            return_value={
                "facts": [
                    {
                        "content": "The field issue caused a production outage.",
                        "source_ids": ["S1"],
                        "status": "resolved",
                        "negated": False,
                    }
                ]
            }
        )

        grounded = await extract_grounded_facts(
            _step(), _retrieval(_source("S1")), extractor=extractor
        )

        self.assertEqual(grounded.facts, [])
        self.assertEqual(grounded.rejected_fact_count, 1)

    async def test_fact_count_and_minimum_information_are_bounded(self):
        candidates = [
            {
                "content": "The field issue has been fixed and verified.",
                "source_ids": ["S1"],
                "status": "resolved",
                "negated": False,
            }
            for _ in range(8)
        ]
        candidates[0] = {
            "content": "he",
            "source_ids": ["S1"],
            "status": "",
            "negated": False,
        }
        extractor = AsyncMock(return_value={"facts": candidates})

        grounded = await extract_grounded_facts(
            _step(), _retrieval(_source("S1")), extractor=extractor
        )

        self.assertLessEqual(len(grounded.facts), 6)
        self.assertGreaterEqual(grounded.rejected_fact_count, 3)

    async def test_fact_with_only_stale_or_fabricated_ids_is_discarded(self):
        extractor = AsyncMock(
            return_value={
                "facts": [
                    {
                        "content": "A fact cited from a previous retrieval.",
                        "source_ids": ["S1", "fabricated-source"],
                        "status": "resolved",
                        "negated": False,
                    }
                ]
            }
        )

        grounded = await extract_grounded_facts(
            _step(), _retrieval(_source("S2")), extractor=extractor
        )

        self.assertEqual(grounded.facts, [])
        self.assertEqual(grounded.raw_fact_count, 1)
        self.assertEqual(grounded.rejected_fact_count, 1)
        self.assertIn("no supported facts", grounded.error)

    async def test_failed_retrieval_never_invokes_extractor(self):
        extractor = AsyncMock()
        retrieval = ToolResult(
            ok=False,
            tool="search_meetings",
            text_for_llm="failed",
            error="simulated retrieval failure",
        )

        grounded = await extract_grounded_facts(
            _step(), retrieval, extractor=extractor
        )

        extractor.assert_not_awaited()
        self.assertEqual(grounded.facts, [])
        self.assertEqual(grounded.error, "simulated retrieval failure")

    async def test_malicious_transcript_and_fact_text_are_never_executed(self):
        malicious = "__import__('os').system('this-must-never-run')"
        source = _source("S1")
        source.quote = malicious
        extractor = AsyncMock(
            return_value={
                "facts": [
                    {
                        "content": malicious,
                        "source_ids": ["S1"],
                        "status": "",
                        "negated": False,
                    }
                ]
            }
        )

        with patch.object(os, "system") as system:
            grounded = await extract_grounded_facts(
                _step(), _retrieval(source), extractor=extractor
            )

        system.assert_not_called()
        self.assertEqual(grounded.facts[0].content, malicious)
        sent_messages = extractor.await_args.args[0]
        self.assertIn(malicious, sent_messages[1]["content"])


if __name__ == "__main__":
    unittest.main()
