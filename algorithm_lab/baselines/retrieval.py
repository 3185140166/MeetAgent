# -*- coding: utf-8 -*-
"""Retrieval baselines for offline algorithm experiments."""

from __future__ import annotations

from typing import Callable, Iterable, Sequence

from algorithm_lab.rerankers import RerankFn

RRF_K = 60
DEFAULT_ORIGINAL_QUERY_WEIGHT = 2.0


def _hit_key(hit: dict) -> str:
    return hit.get("chunk_id") or f"{hit.get('note_id', '')}:{hit.get('text', '')[:80]}"


def _dedupe_hits(hits: Iterable[dict]) -> list[dict]:
    seen: set[str] = set()
    result: list[dict] = []
    for hit in hits:
        key = _hit_key(hit)
        if key in seen:
            continue
        seen.add(key)
        result.append(dict(hit))
    return result


def _rrf_merge(
    query_hits: list[tuple[str, list[dict], float]],
    top_k: int,
) -> list[dict]:
    scores: dict[str, float] = {}
    hits_by_key: dict[str, dict] = {}
    matched_queries: dict[str, list[str]] = {}
    matched_query_weights: dict[str, list[dict]] = {}

    for query, hits, query_weight in query_hits:
        for rank, hit in enumerate(hits, 1):
            key = _hit_key(hit)
            scores[key] = scores.get(key, 0.0) + query_weight / (RRF_K + rank)
            if key not in hits_by_key:
                hits_by_key[key] = dict(hit)
                matched_queries[key] = []
                matched_query_weights[key] = []
            matched_queries[key].append(query)
            matched_query_weights[key].append({"query": query, "weight": query_weight})

    ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)[:top_k]
    merged: list[dict] = []
    for key, score in ranked:
        hit = dict(hits_by_key[key])
        hit["multi_rrf_score"] = score
        hit["matched_queries"] = matched_queries.get(key, [])
        hit["matched_query_weights"] = matched_query_weights.get(key, [])
        merged.append(hit)
    return merged


UserFilter = str | Sequence[str] | None


def _user_filter_kwargs(user_filter: UserFilter) -> dict:
    if user_filter is None or isinstance(user_filter, str):
        return {"user_id": user_filter}
    return {"user_ids": list(user_filter)}


def bm25(query: str, user_id: UserFilter = None, top_k: int = 8) -> list[dict]:
    from app.search.bm25 import search as bm25_search

    return _dedupe_hits(bm25_search(query, top_k=top_k, **_user_filter_kwargs(user_id)))


def llm_sparse_bm25(query: str, user_id: UserFilter = None, top_k: int = 8) -> list[dict]:
    from app.search.bm25 import search_match_query as bm25_search_match_query
    from app.search.sparse_query import build_llm_sparse_match_query

    match_query, sparse_terms = build_llm_sparse_match_query(query)
    if not match_query:
        return bm25(query, user_id=user_id, top_k=top_k)
    hits = bm25_search_match_query(match_query, top_k=top_k, **_user_filter_kwargs(user_id))
    for hit in hits:
        hit["sparse_query"] = match_query
        hit["sparse_terms"] = sparse_terms
    return _dedupe_hits(hits)


def dense(query: str, user_id: UserFilter = None, top_k: int = 8) -> list[dict]:
    from app.embed.encoder import embed_one
    from app.embed.vector_store import search as vector_search

    query_vec = embed_one(query)
    return _dedupe_hits(vector_search(query_vec, top_k=top_k, **_user_filter_kwargs(user_id)))


def hybrid_rrf(query: str, user_id: UserFilter = None, top_k: int = 8) -> list[dict]:
    from app.search.hybrid import search as hybrid_search

    return _dedupe_hits(hybrid_search(query, top_k=top_k, **_user_filter_kwargs(user_id)))


def multi_query(
    queries: list[str],
    user_id: UserFilter,
    top_k: int,
    search_fn: Callable[[str, UserFilter, int], list[dict]],
    query_weights: Sequence[float] | None = None,
    candidate_k: int | None = None,
    rerank_query: str | None = None,
    rerank_fn: RerankFn | None = None,
) -> list[dict]:
    clean_queries: list[str] = []
    weights_by_query: dict[str, float] = {}
    for index, query in enumerate(queries):
        query = str(query or "").strip()
        if not query:
            continue

        weight = 1.0
        if query_weights is not None and index < len(query_weights):
            weight = float(query_weights[index])
        if weight <= 0:
            raise ValueError("query weights must be positive")

        if query in weights_by_query:
            weights_by_query[query] = max(weights_by_query[query], weight)
        else:
            clean_queries.append(query)
            weights_by_query[query] = weight

    candidate_k = max(top_k, int(candidate_k or top_k * 2))
    query_hits = [
        (query, search_fn(query, user_id, candidate_k), weights_by_query[query])
        for query in clean_queries
    ]
    candidates = _rrf_merge(query_hits, top_k=candidate_k)
    candidate_count = len(candidates)
    for candidate_rank, hit in enumerate(candidates, 1):
        hit["multi_rrf_rank"] = candidate_rank
        hit["multi_candidate_count"] = candidate_count

    if rerank_fn is None:
        return candidates[:top_k]
    if not rerank_query:
        raise ValueError("rerank_query is required when rerank_fn is provided")

    rerank_scores = list(rerank_fn(rerank_query, candidates))
    if len(rerank_scores) != len(candidates):
        raise ValueError(
            "reranker returned a different number of scores than candidates: "
            f"{len(rerank_scores)} != {len(candidates)}"
        )
    for hit, score in zip(candidates, rerank_scores):
        hit["rerank_score"] = float(score)
    candidates.sort(
        key=lambda hit: (hit["rerank_score"], hit.get("multi_rrf_score", 0.0)),
        reverse=True,
    )
    return candidates[:top_k]


def multi_query_bm25(
    queries: list[str],
    user_id: UserFilter = None,
    top_k: int = 8,
    query_weights: Sequence[float] | None = None,
    candidate_k: int | None = None,
    rerank_query: str | None = None,
    rerank_fn: RerankFn | None = None,
) -> list[dict]:
    return multi_query(
        queries,
        user_id=user_id,
        top_k=top_k,
        search_fn=bm25,
        query_weights=query_weights,
        candidate_k=candidate_k,
        rerank_query=rerank_query,
        rerank_fn=rerank_fn,
    )


def multi_query_llm_sparse_bm25(
    queries: list[str],
    user_id: UserFilter = None,
    top_k: int = 8,
    query_weights: Sequence[float] | None = None,
    candidate_k: int | None = None,
    rerank_query: str | None = None,
    rerank_fn: RerankFn | None = None,
) -> list[dict]:
    return multi_query(
        queries,
        user_id=user_id,
        top_k=top_k,
        search_fn=llm_sparse_bm25,
        query_weights=query_weights,
        candidate_k=candidate_k,
        rerank_query=rerank_query,
        rerank_fn=rerank_fn,
    )


def multi_query_hybrid(
    queries: list[str],
    user_id: UserFilter = None,
    top_k: int = 8,
    query_weights: Sequence[float] | None = None,
    candidate_k: int | None = None,
    rerank_query: str | None = None,
    rerank_fn: RerankFn | None = None,
) -> list[dict]:
    return multi_query(
        queries,
        user_id=user_id,
        top_k=top_k,
        search_fn=hybrid_rrf,
        query_weights=query_weights,
        candidate_k=candidate_k,
        rerank_query=rerank_query,
        rerank_fn=rerank_fn,
    )


BASELINES = {
    "bm25": bm25,
    "llm_sparse_bm25": llm_sparse_bm25,
    "dense": dense,
    "hybrid_rrf": hybrid_rrf,
    "multi_query_bm25": multi_query_bm25,
    "multi_query_llm_sparse_bm25": multi_query_llm_sparse_bm25,
    "multi_query_hybrid": multi_query_hybrid,
}
