# -*- coding: utf-8 -*-
"""Run offline retrieval evaluation against the local MeetAgent database."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from pathlib import Path

from algorithm_lab.baselines.retrieval import BASELINES
from algorithm_lab.metrics.retrieval_metrics import aggregate_metrics, evaluate_retrieval
from app.storage.db import get_connection

UserFilter = str | list[str] | None


def compute_corpus_chunk_text_sha256(conn: sqlite3.Connection) -> str:
    """Fingerprint the ordered chunk corpus that retrieval labels refer to."""
    digest = hashlib.sha256()
    rows = conn.execute(
        """
        SELECT chunk_id, note_id, COALESCE(user_id, ''), chunk_index, text,
               token_count, char_start, char_end, chunking_version
        FROM chunks ORDER BY chunk_id
        """
    )
    for row in rows:
        payload = list(row)
        digest.update(
            json.dumps(
                payload,
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        digest.update(b"\n")
    return digest.hexdigest()


def validate_chunk_labels(
    dataset: list[dict],
    *,
    conn: sqlite3.Connection | None = None,
) -> dict:
    """Fail fast when a dataset's gold chunk IDs do not exist in the live corpus."""
    labels: set[str] = set()
    labeled_sample_count = 0
    declared_fingerprints: set[str] = set()
    for row_number, sample in enumerate(dataset, 1):
        if not isinstance(sample, dict):
            raise ValueError(f"dataset row {row_number} must be a JSON object")

        raw_labels = sample.get("relevant_chunk_ids")
        if raw_labels is None:
            continue
        if not isinstance(raw_labels, list):
            raise ValueError(
                f"dataset row {row_number} relevant_chunk_ids must be a JSON array"
            )
        if raw_labels:
            labeled_sample_count += 1
            declared = sample.get("corpus_chunk_text_sha256")
            if isinstance(declared, str) and declared.strip():
                declared_fingerprints.add(declared.strip())

        for label_index, chunk_id in enumerate(raw_labels):
            if not isinstance(chunk_id, str) or not chunk_id.strip():
                raise ValueError(
                    f"dataset row {row_number} relevant_chunk_ids[{label_index}] "
                    "must be a non-empty string"
                )
            if chunk_id != chunk_id.strip():
                raise ValueError(
                    f"dataset row {row_number} relevant_chunk_ids[{label_index}] "
                    "must not contain surrounding whitespace"
                )
            labels.add(chunk_id)

    sorted_labels = sorted(labels)
    if not sorted_labels:
        return {
            "sample_count": len(dataset),
            "labeled_sample_count": 0,
            "label_count": 0,
            "found": 0,
            "coverage": None,
        }

    owns_connection = conn is None
    conn = conn or get_connection()
    try:
        found: set[str] = set()
        for start in range(0, len(sorted_labels), 500):
            batch = sorted_labels[start:start + 500]
            placeholders = ", ".join("?" for _ in batch)
            rows = conn.execute(
                f"SELECT chunk_id FROM chunks WHERE chunk_id IN ({placeholders})",
                batch,
            ).fetchall()
            found.update(str(row[0]) for row in rows)
        versions = sorted({
            str(row[0])
            for row in conn.execute(
                "SELECT DISTINCT chunking_version FROM chunks WHERE chunking_version IS NOT NULL"
            ).fetchall()
        })
        corpus_fingerprint = compute_corpus_chunk_text_sha256(conn)
    finally:
        if owns_connection:
            conn.close()

    missing = sorted(labels - found)
    result = {
        "sample_count": len(dataset),
        "labeled_sample_count": labeled_sample_count,
        "label_count": len(sorted_labels),
        "found": len(found),
        "coverage": len(found) / len(sorted_labels),
        "corpus_chunking_versions": versions,
    }
    if missing:
        raise ValueError(
            "evaluation dataset is incompatible with the current chunk corpus: "
            f"found {len(found)}/{len(sorted_labels)} unique relevant_chunk_ids; "
            f"current chunking versions={versions}; missing examples={missing[:5]}. "
            "Remap/review the gold labels before running retrieval metrics."
        )
    if len(declared_fingerprints) != 1 or any(
        not str(sample.get("corpus_chunk_text_sha256") or "").strip()
        for sample in dataset
        if sample.get("relevant_chunk_ids")
    ):
        raise ValueError(
            "every sample with relevant_chunk_ids must declare the same non-empty "
            "corpus_chunk_text_sha256; add it after v2 label remapping/review"
        )
    declared_fingerprint = next(iter(declared_fingerprints))
    if declared_fingerprint != corpus_fingerprint:
        raise ValueError(
            "evaluation corpus fingerprint mismatch: labels were reviewed against "
            f"{declared_fingerprint}, current chunks are {corpus_fingerprint}. "
            "Bump the chunking version and remap/review labels after corpus changes."
        )
    result["corpus_chunk_text_sha256"] = corpus_fingerprint
    return result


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
) -> dict:
    baseline_fn = BASELINES[baseline]
    details: list[dict] = []
    metrics = []
    dataset_user_ids = _dataset_user_ids(dataset)
    for sample in dataset:
        user_filter = _user_filter_for_sample(sample, user_scope, dataset_user_ids)
        hits = baseline_fn(str(sample.get("question") or ""), user_id=user_filter, top_k=top_k)

        item_metrics = evaluate_retrieval(hits, sample)
        metrics.append(item_metrics)
        details.append({
            "id": sample.get("id"),
            "question": sample.get("question"),
            "metrics": item_metrics.to_dict(),
            "top_hits": [
                {
                    "rank": index,
                    "chunk_id": hit.get("chunk_id"),
                    "note_id": hit.get("note_id"),
                    "title": hit.get("title"),
                    "create_time": hit.get("create_time"),
                    "score": hit.get("rrf_score") or hit.get("score"),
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
    label_validation = validate_chunk_labels(dataset)
    report = run_eval(
        dataset,
        baseline=args.baseline,
        top_k=args.top_k,
        user_scope=args.user_scope,
    )
    report["label_validation"] = label_validation

    text = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        output_path = Path(args.output)
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
