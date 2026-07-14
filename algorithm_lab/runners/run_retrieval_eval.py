# -*- coding: utf-8 -*-
"""Run offline retrieval evaluation against the local MeetAgent database."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from algorithm_lab.baselines.retrieval import BASELINES, DEFAULT_ORIGINAL_QUERY_WEIGHT
from algorithm_lab.metrics.retrieval_metrics import aggregate_metrics, evaluate_retrieval
from algorithm_lab.rerankers import DEFAULT_RERANKER_MODEL, build_cross_encoder_scorer

UserFilter = str | list[str] | None


def load_jsonl(path: Path) -> list[dict]:
    rows: list[dict] = []
    with path.open("r", encoding="utf-8") as f:
        for line_no, line in enumerate(f, 1):
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ValueError(f"Invalid JSONL at {path}:{line_no}: {exc}") from exc
    return rows


def _merge_original_and_rewrites(
    question: str,
    rewrites: list,
    max_rewrites: int,
) -> list[str]:
    question = str(question or "").strip()
    queries = [question] if question else []
    if max_rewrites == 0:
        return queries
    seen = set(queries)
    for value in rewrites or []:
        query = str(value or "").strip()
        if not query or query in seen:
            continue
        seen.add(query)
        queries.append(query)
        if len(queries) - (1 if question else 0) >= max_rewrites:
            break
    return queries


def _queries_for_sample(sample: dict, max_rewrites: int = 3) -> list[str]:
    queries = sample.get("queries")
    rewrites = queries if isinstance(queries, list) else []
    return _merge_original_and_rewrites(
        str(sample.get("question") or ""),
        rewrites,
        max_rewrites=max_rewrites,
    )


def _agent_queries_for_sample(sample: dict, max_rewrites: int = 3) -> list[str]:
    from algorithm_lab.agent_query_generation import generate_multi_queries

    question = str(sample.get("question") or "")
    rewrites = generate_multi_queries(question)
    return _merge_original_and_rewrites(question, rewrites, max_rewrites=max_rewrites)


def _dataset_user_ids(dataset: list[dict]) -> list[str]:
    return sorted({
        str(sample.get("user_id")).strip()
        for sample in dataset
        if str(sample.get("user_id") or "").strip()
    })


def _user_filter_for_sample(sample: dict, user_scope: str, dataset_user_ids: list[str]) -> UserFilter:
    if user_scope == "sample":
        return str(sample.get("user_id") or "").strip() or None
    if user_scope == "dataset":
        return dataset_user_ids or None
    if user_scope == "all":
        return None
    raise ValueError(f"unknown user_scope: {user_scope}")


def run_eval(
    dataset: list[dict],
    baseline: str,
    top_k: int,
    user_scope: str = "dataset",
    multi_query_source: str = "dataset",
    multi_query_original_weight: float = DEFAULT_ORIGINAL_QUERY_WEIGHT,
    multi_query_max_rewrites: int = 3,
    multi_query_candidate_k: int = 30,
    multi_query_reranker: str = "cross_encoder",
    reranker_model: str = DEFAULT_RERANKER_MODEL,
    reranker_batch_size: int = 16,
    reranker_max_length: int = 512,
    reranker_device: str = "",
) -> dict:
    if multi_query_source not in {"dataset", "agent"}:
        raise ValueError(f"unknown multi_query_source: {multi_query_source}")
    if multi_query_original_weight <= 0:
        raise ValueError("multi_query_original_weight must be positive")
    if multi_query_max_rewrites < 0:
        raise ValueError("multi_query_max_rewrites must not be negative")
    if baseline.startswith("multi_query") and multi_query_candidate_k < top_k:
        raise ValueError("multi_query_candidate_k must be at least top_k")
    if multi_query_reranker not in {"cross_encoder", "none"}:
        raise ValueError(f"unknown multi_query_reranker: {multi_query_reranker}")
    baseline_fn = BASELINES[baseline]
    details: list[dict] = []
    metrics = []
    dataset_user_ids = _dataset_user_ids(dataset)
    rerank_fn = None
    if baseline.startswith("multi_query") and multi_query_reranker == "cross_encoder":
        rerank_fn = build_cross_encoder_scorer(
            model_name_or_path=reranker_model,
            batch_size=reranker_batch_size,
            max_length=reranker_max_length,
            device=reranker_device,
        )

    for sample in dataset:
        user_filter = _user_filter_for_sample(sample, user_scope, dataset_user_ids)
        if baseline.startswith("multi_query"):
            queries = (
                _agent_queries_for_sample(sample, max_rewrites=multi_query_max_rewrites)
                if multi_query_source == "agent"
                else _queries_for_sample(sample, max_rewrites=multi_query_max_rewrites)
            )
            query_weights = (
                [multi_query_original_weight] + [1.0] * (len(queries) - 1)
                if queries
                else []
            )
            hits = baseline_fn(
                queries,
                user_id=user_filter,
                top_k=top_k,
                query_weights=query_weights,
                candidate_k=multi_query_candidate_k,
                rerank_query=str(sample.get("question") or ""),
                rerank_fn=rerank_fn,
            )
        else:
            queries = None
            query_weights = None
            hits = baseline_fn(str(sample.get("question") or ""), user_id=user_filter, top_k=top_k)

        item_metrics = evaluate_retrieval(hits, sample)
        metrics.append(item_metrics)
        details.append({
            "id": sample.get("id"),
            "question": sample.get("question"),
            "queries": queries,
            "query_weights": query_weights,
            "candidate_count": (
                hits[0].get("multi_candidate_count") if hits else 0
            ),
            "metrics": item_metrics.to_dict(),
            "top_hits": [
                {
                    "rank": index,
                    "chunk_id": hit.get("chunk_id"),
                    "note_id": hit.get("note_id"),
                    "title": hit.get("title"),
                    "create_time": hit.get("create_time"),
                    "score": (
                        hit.get("rerank_score")
                        if hit.get("rerank_score") is not None
                        else hit.get("multi_rrf_score") or hit.get("rrf_score") or hit.get("score")
                    ),
                    "rerank_score": hit.get("rerank_score"),
                    "multi_rrf_score": hit.get("multi_rrf_score"),
                    "multi_rrf_rank": hit.get("multi_rrf_rank"),
                    "multi_candidate_count": hit.get("multi_candidate_count"),
                    "matched_queries": hit.get("matched_queries"),
                    "matched_query_weights": hit.get("matched_query_weights"),
                    "text_preview": str(hit.get("text") or "")[:160],
                }
                for index, hit in enumerate(hits, 1)
            ],
            "user_filter": user_filter,
        })

    return {
        "baseline": baseline,
        "top_k": top_k,
        "user_scope": user_scope,
        "multi_query_source": multi_query_source if baseline.startswith("multi_query") else None,
        "multi_query_original_weight": (
            multi_query_original_weight if baseline.startswith("multi_query") else None
        ),
        "multi_query_max_rewrites": (
            multi_query_max_rewrites if baseline.startswith("multi_query") else None
        ),
        "multi_query_candidate_k": (
            multi_query_candidate_k if baseline.startswith("multi_query") else None
        ),
        "multi_query_reranker": (
            multi_query_reranker if baseline.startswith("multi_query") else None
        ),
        "reranker_model": (
            reranker_model
            if baseline.startswith("multi_query") and multi_query_reranker == "cross_encoder"
            else None
        ),
        "dataset_user_ids": dataset_user_ids,
        "summary": aggregate_metrics(metrics),
        "details": details,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run MeetAgent retrieval baseline evaluation")
    parser.add_argument("--dataset", required=True, help="JSONL evaluation dataset")
    parser.add_argument("--baseline", choices=sorted(BASELINES), default="bm25")
    parser.add_argument("--top-k", type=int, default=8)
    parser.add_argument(
        "--multi-query-source",
        choices=["dataset", "agent"],
        default="dataset",
        help=(
            "For multi_query_* baselines: dataset=use sample.queries; "
            "agent=ask the production Agent to call multi_search_meetings."
        ),
    )
    parser.add_argument(
        "--multi-query-original-weight",
        type=float,
        default=DEFAULT_ORIGINAL_QUERY_WEIGHT,
        help="RRF weight for the original question; generated rewrites use weight 1.0.",
    )
    parser.add_argument(
        "--multi-query-max-rewrites",
        type=int,
        default=3,
        help="Maximum number of rewrites in addition to the original question.",
    )
    parser.add_argument(
        "--multi-query-candidate-k",
        type=int,
        default=30,
        help="RRF candidate pool size before reranking; must be at least top-k.",
    )
    parser.add_argument(
        "--multi-query-reranker",
        choices=["cross_encoder", "none"],
        default="cross_encoder",
        help="Final ranking method for multi-query candidates.",
    )
    parser.add_argument(
        "--reranker-model",
        default=DEFAULT_RERANKER_MODEL,
        help="Local path or Hugging Face model ID for the CrossEncoder reranker.",
    )
    parser.add_argument("--reranker-batch-size", type=int, default=16)
    parser.add_argument("--reranker-max-length", type=int, default=512)
    parser.add_argument(
        "--reranker-device",
        default="",
        help="Optional torch device such as cuda, cuda:0, or cpu; empty means auto.",
    )
    parser.add_argument(
        "--user-scope",
        choices=["sample", "dataset", "all"],
        default="dataset",
        help=(
            "Candidate chunk scope: sample=only sample.user_id; "
            "dataset=all user_ids present in the dataset; all=no user filter."
        ),
    )
    parser.add_argument("--output", default="", help="Optional JSON report path")
    args = parser.parse_args()

    dataset = load_jsonl(Path(args.dataset))
    report = run_eval(
        dataset,
        baseline=args.baseline,
        top_k=args.top_k,
        user_scope=args.user_scope,
        multi_query_source=args.multi_query_source,
        multi_query_original_weight=args.multi_query_original_weight,
        multi_query_max_rewrites=args.multi_query_max_rewrites,
        multi_query_candidate_k=args.multi_query_candidate_k,
        multi_query_reranker=args.multi_query_reranker,
        reranker_model=args.reranker_model,
        reranker_batch_size=args.reranker_batch_size,
        reranker_max_length=args.reranker_max_length,
        reranker_device=args.reranker_device,
    )

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
