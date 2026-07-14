# -*- coding: utf-8 -*-
"""Compare multiple retrieval baselines on the same dataset."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from algorithm_lab.baselines.retrieval import BASELINES, DEFAULT_ORIGINAL_QUERY_WEIGHT
from algorithm_lab.rerankers import DEFAULT_RERANKER_MODEL
from algorithm_lab.runners.run_retrieval_eval import load_jsonl, run_eval


def _format_float(value: float) -> str:
    return f"{value:.4f}"


def main() -> None:
    parser = argparse.ArgumentParser(description="Compare MeetAgent retrieval baselines")
    parser.add_argument("--dataset", required=True, help="JSONL evaluation dataset")
    parser.add_argument(
        "--baselines",
        nargs="+",
        default=["bm25", "multi_query_bm25"],
        choices=sorted(BASELINES),
    )
    parser.add_argument("--top-k", type=int, default=8)
    parser.add_argument(
        "--multi-query-source",
        choices=["dataset", "agent"],
        default="dataset",
        help="For multi_query_* baselines: use dataset queries or dynamically generated Agent queries.",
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
    reports = [
        run_eval(
            dataset,
            baseline=baseline,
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
        for baseline in args.baselines
    ]

    rows = []
    for report in reports:
        summary = report["summary"]
        rows.append({
            "baseline": report["baseline"],
            "sample_count": summary["sample_count"],
            "hit_rate": summary["hit_rate"],
            "recall": summary["recall"],
            "mrr": summary["mrr"],
            "keyword_hit_rate": summary["keyword_hit_rate"],
            "avg_result_count": summary["avg_result_count"],
        })

    print("| baseline | samples | hit_rate | recall | mrr | keyword_hit_rate | avg_results |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in rows:
        print(
            f"| {row['baseline']} | {row['sample_count']} | "
            f"{_format_float(row['hit_rate'])} | {_format_float(row['recall'])} | "
            f"{_format_float(row['mrr'])} | {_format_float(row['keyword_hit_rate'])} | "
            f"{_format_float(row['avg_result_count'])} |"
        )

    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(
                {
                    "top_k": args.top_k,
                    "user_scope": args.user_scope,
                    "multi_query_source": args.multi_query_source,
                    "multi_query_original_weight": args.multi_query_original_weight,
                    "multi_query_max_rewrites": args.multi_query_max_rewrites,
                    "multi_query_candidate_k": args.multi_query_candidate_k,
                    "multi_query_reranker": args.multi_query_reranker,
                    "reranker_model": args.reranker_model,
                    "rows": rows,
                    "reports": reports,
                },
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )


if __name__ == "__main__":
    main()
