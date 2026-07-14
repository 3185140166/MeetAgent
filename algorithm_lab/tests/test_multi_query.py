from __future__ import annotations

import unittest
from unittest.mock import patch

from algorithm_lab.baselines.retrieval import multi_query
from algorithm_lab.runners.run_retrieval_eval import (
    _agent_queries_for_sample,
    _queries_for_sample,
)


class MultiQueryPlanningTests(unittest.TestCase):
    def test_dataset_queries_keep_original_and_cap_rewrites(self) -> None:
        sample = {
            "question": "original question",
            "queries": [
                "rewrite one",
                "original question",
                "rewrite two",
                "rewrite three",
                "rewrite four",
            ],
        }

        self.assertEqual(
            _queries_for_sample(sample, max_rewrites=3),
            ["original question", "rewrite one", "rewrite two", "rewrite three"],
        )

    def test_zero_rewrites_uses_only_original(self) -> None:
        sample = {"question": "original question", "queries": ["rewrite one"]}

        self.assertEqual(
            _queries_for_sample(sample, max_rewrites=0),
            ["original question"],
        )

    @patch(
        "algorithm_lab.agent_query_generation.generate_multi_queries",
        return_value=["rewrite one", "original question", "rewrite two"],
    )
    def test_agent_queries_keep_original_without_duplicates(self, _generate) -> None:
        sample = {"question": "original question"}

        self.assertEqual(
            _agent_queries_for_sample(sample, max_rewrites=3),
            ["original question", "rewrite one", "rewrite two"],
        )


class WeightedRrfTests(unittest.TestCase):
    def test_original_query_weight_is_applied(self) -> None:
        hits = {
            "original": [
                {"chunk_id": "relevant", "text": "relevant"},
                {"chunk_id": "other", "text": "other"},
            ],
            "rewrite": [
                {"chunk_id": "other", "text": "other"},
                {"chunk_id": "generic", "text": "generic"},
            ],
        }

        def search(query: str, _user_id, _top_k: int) -> list[dict]:
            return hits[query]

        result = multi_query(
            ["original", "rewrite"],
            user_id=None,
            top_k=3,
            search_fn=search,
            query_weights=[2.0, 1.0],
        )

        self.assertEqual(result[0]["chunk_id"], "other")
        self.assertEqual(result[1]["chunk_id"], "relevant")
        self.assertEqual(
            result[1]["matched_query_weights"],
            [{"query": "original", "weight": 2.0}],
        )

    def test_duplicate_query_keeps_highest_weight(self) -> None:
        calls = []

        def search(query: str, _user_id, _top_k: int) -> list[dict]:
            calls.append(query)
            return [{"chunk_id": "relevant", "text": "relevant"}]

        result = multi_query(
            ["same", "same"],
            user_id=None,
            top_k=1,
            search_fn=search,
            query_weights=[1.0, 2.0],
        )

        self.assertEqual(calls, ["same"])
        self.assertEqual(result[0]["multi_rrf_score"], 2.0 / 61)

    def test_cross_encoder_scores_control_final_order(self) -> None:
        requested_sizes = []
        hits = {
            "original": [
                {"chunk_id": "rrf-first", "text": "broad result"},
                {"chunk_id": "relevant", "text": "exact answer"},
            ],
            "rewrite": [
                {"chunk_id": "rrf-first", "text": "broad result"},
                {"chunk_id": "other", "text": "other result"},
            ],
        }

        def search(query: str, _user_id, requested_k: int) -> list[dict]:
            requested_sizes.append(requested_k)
            return hits[query]

        def rerank(question: str, candidates: list[dict]) -> list[float]:
            self.assertEqual(question, "original question")
            return [
                10.0 if hit["chunk_id"] == "relevant" else 0.0
                for hit in candidates
            ]

        result = multi_query(
            ["original", "rewrite"],
            user_id=None,
            top_k=2,
            search_fn=search,
            query_weights=[2.0, 1.0],
            candidate_k=30,
            rerank_query="original question",
            rerank_fn=rerank,
        )

        self.assertEqual(requested_sizes, [30, 30])
        self.assertEqual(result[0]["chunk_id"], "relevant")
        self.assertEqual(result[0]["rerank_score"], 10.0)
        self.assertGreater(result[0]["multi_rrf_rank"], 1)

    def test_reranker_must_score_every_candidate(self) -> None:
        def search(_query: str, _user_id, _requested_k: int) -> list[dict]:
            return [{"chunk_id": "one", "text": "one"}]

        with self.assertRaisesRegex(ValueError, "different number of scores"):
            multi_query(
                ["original"],
                user_id=None,
                top_k=1,
                search_fn=search,
                candidate_k=20,
                rerank_query="original",
                rerank_fn=lambda _question, _candidates: [],
            )


if __name__ == "__main__":
    unittest.main()
