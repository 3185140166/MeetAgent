# -*- coding: utf-8 -*-
"""ChromaDB 向量存储封装。

持久化路径：data/chroma/
Collection：meet_chunks
文档 ID：chunk_id（与 SQLite chunks 表对应）
Metadata：chunk_id, note_id, user_id, chunking_version（用于过滤和版本校验）
"""
from typing import List, Dict, Optional, Sequence
import os
import chromadb
from app.config import CHROMA_COLLECTION, CHROMA_PATH, CHUNKING_VERSION, EMBED_DIM

_COLLECTION_NAME = CHROMA_COLLECTION
_client = None
_collection = None


def _get_collection():
    global _client, _collection
    if _collection is None:
        chroma_path = CHROMA_PATH
        os.makedirs(chroma_path, exist_ok=True)
        _client = chromadb.PersistentClient(path=chroma_path)
        _collection = _client.get_or_create_collection(
            name=_COLLECTION_NAME,
            metadata={"hnsw:space": "cosine"},
        )
    return _collection


def _normalized_chunking_version(value: Optional[str]) -> str:
    """确保 Chroma metadata 始终收到非空字符串。"""
    normalized = str(value).strip() if value is not None else ""
    return normalized or CHUNKING_VERSION


def upsert(
    chunk_id: str,
    note_id: str,
    user_id: str,
    text: str,
    embedding: List[float],
    chunking_version: Optional[str] = None,
) -> None:
    if len(embedding) != EMBED_DIM:
        raise ValueError(
            f"embedding dimension mismatch: expected {EMBED_DIM}, got {len(embedding)}"
        )
    col = _get_collection()
    col.upsert(
        ids=[chunk_id],
        embeddings=[embedding],
        documents=[text],
        metadatas=[{
            "chunk_id": chunk_id,
            "note_id": note_id,
            "user_id": user_id,
            "chunking_version": _normalized_chunking_version(chunking_version),
        }],
    )


def upsert_batch(
    chunk_ids: List[str],
    note_ids: List[str],
    user_ids: List[str],
    texts: List[str],
    embeddings: List[List[float]],
    chunking_versions: Optional[Sequence[Optional[str]]] = None,
) -> None:
    lengths = {
        "chunk_ids": len(chunk_ids),
        "note_ids": len(note_ids),
        "user_ids": len(user_ids),
        "texts": len(texts),
        "embeddings": len(embeddings),
    }
    if chunking_versions is not None:
        lengths["chunking_versions"] = len(chunking_versions)

    expected = lengths["chunk_ids"]
    mismatched = {name: size for name, size in lengths.items() if size != expected}
    if mismatched:
        rendered = ", ".join(f"{name}={size}" for name, size in lengths.items())
        raise ValueError(f"batch parameter lengths mismatch: {rendered}")
    if expected == 0:
        raise ValueError("batch must contain at least one chunk")

    invalid = [len(vector) for vector in embeddings if len(vector) != EMBED_DIM]
    if invalid:
        raise ValueError(
            f"embedding dimension mismatch: expected {EMBED_DIM}, got {invalid[0]}"
        )
    versions = (
        [_normalized_chunking_version(value) for value in chunking_versions]
        if chunking_versions is not None
        else [CHUNKING_VERSION] * expected
    )
    col = _get_collection()
    col.upsert(
        ids=chunk_ids,
        embeddings=embeddings,
        documents=texts,
        metadatas=[
            {
                "chunk_id": cid,
                "note_id": nid,
                "user_id": uid,
                "chunking_version": version,
            }
            for cid, nid, uid, version in zip(
                chunk_ids, note_ids, user_ids, versions
            )
        ],
    )


def search(
    query_embedding: List[float],
    user_id: Optional[str] = None,
    user_ids: Optional[Sequence[str]] = None,
    top_k: int = 8,
) -> List[Dict]:
    """向量相似度检索，返回格式与 BM25 search 一致。"""
    col = _get_collection()
    clean_user_ids = [str(uid).strip() for uid in (user_ids or []) if str(uid).strip()]
    if user_id and not clean_user_ids:
        clean_user_ids = [user_id]
    version_filter = {"chunking_version": CHUNKING_VERSION}
    if len(clean_user_ids) == 1:
        where = {
            "$and": [version_filter, {"user_id": clean_user_ids[0]}],
        }
    elif clean_user_ids:
        where = {
            "$and": [version_filter, {"user_id": {"$in": clean_user_ids}}],
        }
    else:
        where = version_filter
    results = col.query(
        query_embeddings=[query_embedding],
        n_results=top_k,
        where=where,
        include=["metadatas", "documents", "distances"],
    )

    hits = []
    for i, chunk_id in enumerate(results["ids"][0]):
        meta = results["metadatas"][0][i]
        distance = results["distances"][0][i]
        hits.append({
            "chunk_id": chunk_id,
            "note_id": meta["note_id"],
            "user_id": meta["user_id"],
            "score": 1 - distance,   # cosine distance → similarity
            "text": results["documents"][0][i],
        })
    return hits


def count() -> int:
    return _get_collection().count()


def validate_existing_index_scope(
    expected_chunk_ids: Sequence[str],
    *,
    user_id: Optional[str] = None,
) -> int:
    """Reject stale/orphan Chroma rows before an incremental upsert."""
    col = _get_collection()
    expected = {str(chunk_id) for chunk_id in expected_chunk_ids}
    existing: set[str] = set()
    versions: set[str] = set()
    offset = 0
    page_size = 2000
    where = {"user_id": str(user_id)} if user_id else None
    while True:
        page = col.get(
            where=where,
            limit=page_size,
            offset=offset,
            include=["metadatas"],
        )
        page_ids = [str(item) for item in (page.get("ids") or [])]
        if not page_ids:
            break
        metadatas = page.get("metadatas") or []
        if len(page_ids) != len(metadatas):
            raise ValueError("Chroma ID/metadata lengths do not match")
        existing.update(page_ids)
        versions.update(str(meta.get("chunking_version") or "") for meta in metadatas)
        offset += len(page_ids)
    orphans = sorted(existing - expected)
    if orphans:
        raise ValueError(
            f"Chroma contains {len(orphans)} orphan chunk IDs in this scope; "
            "run rebuild_retrieval_stores.py instead. "
            f"Examples: {orphans[:5]}"
        )
    if versions and versions != {CHUNKING_VERSION}:
        raise ValueError(
            f"Chroma contains incompatible chunking versions {sorted(versions)}; "
            "run rebuild_retrieval_stores.py instead"
        )
    return len(existing)
