# -*- coding: utf-8 -*-
"""Retrieval baselines for offline algorithm experiments."""

from __future__ import annotations

from typing import Iterable, Sequence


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


BASELINES = {
    "bm25": bm25,
    "llm_sparse_bm25": llm_sparse_bm25,
    "dense": dense,
    "hybrid_rrf": hybrid_rrf,
}
