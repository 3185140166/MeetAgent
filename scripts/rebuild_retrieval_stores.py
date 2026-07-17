# -*- coding: utf-8 -*-
"""Safely rebuild token-aware chunks, FTS5, and Chroma from raw meeting JSON.

The command builds everything in staging, validates it, and only then swaps the
live SQLite database and Chroma directory. The previous state and human-readable
inventories are retained under ``data/backups/``.

Linux/macOS example:
    python scripts/rebuild_retrieval_stores.py --data-dir test_meetingdata --yes
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import math
import os
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from app.config import (  # noqa: E402
    CHROMA_COLLECTION,
    CHROMA_PATH,
    CHUNKING_VERSION,
    CHUNK_OVERLAP_TOKENS,
    CHUNK_SIZE_TOKENS,
    CHUNK_TARGET_TOKENS,
    CHUNK_TOKENIZER_MODEL,
    DASHSCOPE_BASE_URL,
    DB_PATH,
    DASHSCOPE_EMBEDDING_MODEL,
    EMBED_DIM,
    EMBED_LOCAL_MODEL,
    EMBED_MAX_SEQ_LENGTH,
    EMBED_PROVIDER,
)
from app.ingest.chunker import (  # noqa: E402
    chunk_segments,
    get_chunk_tokenizer,
    get_effective_max_seq_length,
)
from app.storage.db import ensure_schema_migrations  # noqa: E402
from app.storage.maintenance import rebuild_maintenance_window  # noqa: E402


TABLES = (
    "meetings",
    "chunks",
    "fts_chunks",
    "meeting_summaries",
    "action_items",
    "decisions",
    "risks",
    "entities",
    "chat_sessions",
    "chat_messages",
    "session_summaries",
    "memories",
    "memory_fts",
    "agent_tasks",
    "agent_task_steps",
    "agent_task_events",
    "agent_eval_samples",
)
MEMORY_TABLES = (
    ("chat_sessions", "session_id"),
    ("chat_messages", "id"),
    ("session_summaries", "session_id"),
    ("memories", "memory_id"),
    ("memory_fts", "memory_id"),
)
MEMORY_AUTHORITATIVE_TABLES = MEMORY_TABLES[:-1]
STRUCTURED_TABLES = (
    ("meeting_summaries", "note_id"),
    ("action_items", "id"),
    ("decisions", "id"),
    ("risks", "id"),
    ("entities", "id"),
)
OPERATIONAL_TABLES = (
    ("meetings", "note_id"),
    ("agent_tasks", "task_id"),
    ("agent_task_steps", "step_id"),
    ("agent_task_events", "id"),
    ("agent_eval_samples", "sample_id"),
)


def _project_path(value: str | Path) -> Path:
    path = Path(value)
    if not path.is_absolute():
        path = PROJECT_ROOT / path
    path = path.resolve()
    if path != PROJECT_ROOT and PROJECT_ROOT not in path.parents:
        raise ValueError(f"path must stay inside project workspace: {path}")
    return path


def _is_within(path: Path, directory: Path) -> bool:
    return path == directory or directory in path.parents


def _filesystem_device(path: Path) -> int:
    candidate = path
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    return int(candidate.stat().st_dev)


def _validate_path_layout(
    *,
    db_path: Path,
    chroma_path: Path,
    backup_dir: Path | None = None,
) -> None:
    """Reject layouts where activation could move a live path into itself."""
    if _is_within(db_path, chroma_path) or _is_within(chroma_path, db_path):
        raise ValueError("DB_PATH and CHROMA_PATH must not contain one another")
    if (
        db_path.anchor.lower() != chroma_path.anchor.lower()
        or _filesystem_device(db_path) != _filesystem_device(chroma_path)
    ):
        raise ValueError("DB_PATH and CHROMA_PATH must be on the same filesystem")
    if backup_dir is None:
        return
    if (
        backup_dir.anchor.lower() != db_path.anchor.lower()
        or _filesystem_device(backup_dir) != _filesystem_device(db_path)
    ):
        raise ValueError("backup directory must share the live database filesystem")
    if _is_within(db_path, backup_dir) or _is_within(chroma_path, backup_dir):
        raise ValueError("backup directory must not contain a live database or Chroma path")
    if _is_within(backup_dir, chroma_path):
        raise ValueError("backup directory must not be inside the live Chroma directory")


def _write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True),
        encoding="utf-8",
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _canonical_hash(payload: Any) -> str:
    raw = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _tree_fingerprint(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "exists": False,
            "files": 0,
            "bytes": 0,
            "metadata_sha256": None,
            "content_sha256": None,
        }
    rows: list[str] = []
    content_digest = hashlib.sha256()
    total_bytes = 0
    for item in sorted(p for p in path.rglob("*") if p.is_file()):
        stat = item.stat()
        relative = item.relative_to(path).as_posix()
        total_bytes += stat.st_size
        rows.append(f"{relative}\t{stat.st_size}\t{stat.st_mtime_ns}")
        content_digest.update(f"{relative}\0{_sha256_file(item)}\n".encode("utf-8"))
    return {
        "exists": True,
        "files": len(rows),
        "bytes": total_bytes,
        "metadata_sha256": hashlib.sha256("\n".join(rows).encode("utf-8")).hexdigest(),
        "content_sha256": content_digest.hexdigest(),
    }


def _tree_size(path: Path) -> int:
    if not path.exists():
        return 0
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _artifact_manifest(configured_path: str) -> dict[str, Any]:
    model_path = Path(configured_path)
    if not model_path.is_absolute():
        model_path = (PROJECT_ROOT / model_path).resolve()
    result: dict[str, Any] = {
        "configured_model": configured_path,
        "local_path": None,
        "files_sha256": None,
    }
    if not model_path.exists():
        return result
    result["local_path"] = str(model_path)
    digest = hashlib.sha256()
    files = 0
    total_bytes = 0
    for path in sorted(p for p in model_path.rglob("*") if p.is_file()):
        relative = path.relative_to(model_path).as_posix()
        file_hash = _sha256_file(path)
        digest.update(f"{relative}\t{file_hash}\n".encode("utf-8"))
        files += 1
        total_bytes += path.stat().st_size
    result.update(files=files, bytes=total_bytes, files_sha256=digest.hexdigest())
    return result


def _dependency_versions() -> dict[str, str | None]:
    result: dict[str, str | None] = {}
    for package in (
        "sentence-transformers",
        "transformers",
        "tokenizers",
        "torch",
        "chromadb",
    ):
        try:
            result[package] = importlib.metadata.version(package)
        except importlib.metadata.PackageNotFoundError:
            result[package] = None
    return result


def _model_manifest() -> dict[str, Any]:
    embedding_model: dict[str, Any]
    if EMBED_PROVIDER == "local":
        embedding_model = _artifact_manifest(EMBED_LOCAL_MODEL)
    else:
        embedding_model = {
            "configured_model": DASHSCOPE_EMBEDDING_MODEL,
            "local_path": None,
            "files_sha256": None,
        }
    chunk_tokenizer = (
        dict(embedding_model)
        if EMBED_PROVIDER == "local" and CHUNK_TOKENIZER_MODEL == EMBED_LOCAL_MODEL
        else _artifact_manifest(CHUNK_TOKENIZER_MODEL)
    )
    return {
        "embedding_provider": EMBED_PROVIDER,
        "embedding_model": embedding_model,
        "chunk_tokenizer": chunk_tokenizer,
        "dependency_versions": _dependency_versions(),
    }


def _target_config() -> dict[str, Any]:
    return {
        "embedding_provider": EMBED_PROVIDER,
        "embedding_remote_model": (
            DASHSCOPE_EMBEDDING_MODEL if EMBED_PROVIDER == "dashscope" else None
        ),
        "embedding_remote_base_url_sha256": (
            hashlib.sha256(DASHSCOPE_BASE_URL.encode("utf-8")).hexdigest()
            if EMBED_PROVIDER == "dashscope"
            else None
        ),
        "embedding_dimension": EMBED_DIM,
        "configured_embedding_max_sequence_length": EMBED_MAX_SEQ_LENGTH,
        "effective_embedding_max_sequence_length": get_effective_max_seq_length(),
        "chunk_tokenizer_model": CHUNK_TOKENIZER_MODEL,
        "chunk_target_tokens": CHUNK_TARGET_TOKENS,
        "chunk_size_content_tokens": CHUNK_SIZE_TOKENS,
        "chunk_overlap_tokens": CHUNK_OVERLAP_TOKENS,
        "chunking_version": CHUNKING_VERSION,
        "chroma_collection": CHROMA_COLLECTION,
        "chunker_source_sha256": _sha256_file(
            PROJECT_ROOT / "app" / "ingest" / "chunker.py"
        ),
        "encoder_source_sha256": _sha256_file(
            PROJECT_ROOT / "app" / "embed" / "encoder.py"
        ),
        "dependency_versions": _dependency_versions(),
        "python_version": sys.version.split()[0],
    }


def _connect(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), timeout=60)
    conn.row_factory = sqlite3.Row
    return conn


@contextmanager
def _closing_connection(path: Path):
    conn = _connect(path)
    try:
        yield conn
    finally:
        conn.close()


def _assert_no_sqlite_sidecars(path: Path) -> None:
    present = [
        str(Path(f"{path}{suffix}"))
        for suffix in ("-wal", "-shm", "-journal")
        if Path(f"{path}{suffix}").exists()
    ]
    if present:
        raise RuntimeError(
            "SQLite sidecar files are present. Stop the application, checkpoint/close "
            f"the database, then retry: {present}"
        )


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name = ? LIMIT 1", (table,)
    ).fetchone() is not None


def _table_counts(conn: sqlite3.Connection) -> dict[str, int]:
    return {
        table: int(conn.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        for table in TABLES
        if _table_exists(conn, table)
    }


def _export_tables(
    conn: sqlite3.Connection,
    tables: Iterable[tuple[str, str]],
) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = {}
    for table, order_by in tables:
        if not _table_exists(conn, table):
            result[table] = []
            continue
        rows = conn.execute(
            f'SELECT * FROM "{table}" ORDER BY "{order_by}"'
        ).fetchall()
        result[table] = [dict(row) for row in rows]
    return result


def _load_sources(data_dir: Path) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    paths = sorted(data_dir.glob("*_meetings.json"))
    if not paths:
        raise ValueError(f"no *_meetings.json files found in {data_dir}")
    meetings: dict[str, dict[str, Any]] = {}
    files: list[dict[str, Any]] = []
    for path in paths:
        with path.open(encoding="utf-8") as handle:
            payload = json.load(handle)
        if not isinstance(payload, list):
            raise ValueError(f"expected a JSON list: {path}")
        files.append(
            {
                "path": str(path.relative_to(PROJECT_ROOT)),
                "meetings": len(payload),
                "bytes": path.stat().st_size,
                "sha256": _sha256_file(path),
            }
        )
        for meeting in payload:
            note_id = str(meeting.get("note_id") or "").strip()
            if not note_id:
                continue
            if note_id in meetings:
                raise ValueError(f"duplicate note_id in raw JSON: {note_id}")
            meetings[note_id] = meeting
    return meetings, files


def _validate_source_parity(
    conn: sqlite3.Connection,
    raw_meetings: dict[str, dict[str, Any]],
) -> list[sqlite3.Row]:
    db_rows = conn.execute(
        "SELECT note_id, user_id, raw_json_path FROM meetings ORDER BY note_id"
    ).fetchall()
    db_ids = {str(row["note_id"]) for row in db_rows}
    raw_ids = set(raw_meetings)
    if db_ids != raw_ids:
        missing_raw = sorted(db_ids - raw_ids)[:10]
        missing_db = sorted(raw_ids - db_ids)[:10]
        raise ValueError(
            f"raw/DB meeting mismatch: missing_raw={missing_raw}, missing_db={missing_db}"
        )
    mismatches = []
    for row in db_rows:
        raw_user = str(raw_meetings[str(row["note_id"])].get("userid") or "")
        if raw_user != str(row["user_id"] or ""):
            mismatches.append((row["note_id"], row["user_id"], raw_user))
    if mismatches:
        raise ValueError(f"raw/DB user mismatch: {mismatches[:10]}")
    return db_rows


def _percentile(values: list[int], quantile: float) -> int:
    if not values:
        return 0
    ordered = sorted(values)
    index = round((len(ordered) - 1) * quantile)
    return int(ordered[index])


def _chunk_stats(
    raw_meetings: dict[str, dict[str, Any]],
    *,
    insert_conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    tokenizer = get_chunk_tokenizer()
    token_counts: list[int] = []
    char_counts: list[int] = []
    chunk_ids: set[str] = set()
    raw_chars = 0
    transcript_chars = 0
    empty_meetings: list[str] = []
    started = time.time()

    insert_sql = """
        INSERT INTO chunks
          (chunk_id, note_id, user_id, chunk_index, speaker, text, search_text,
           char_count, token_count, char_start, char_end, chunking_version)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """
    fts_sql = """
        INSERT INTO fts_chunks (chunk_id, note_id, user_id, search_text)
        VALUES (?, ?, ?, ?)
    """

    for meeting_index, note_id in enumerate(sorted(raw_meetings), start=1):
        meeting = raw_meetings[note_id]
        user_id = str(meeting.get("userid") or "")
        segments = meeting.get("asr_segment") or []
        clean_texts = [str(seg.get("text") or "").strip() for seg in segments]
        clean_texts = [text for text in clean_texts if text]
        raw_chars += sum(map(len, clean_texts))
        transcript_chars += sum(map(len, clean_texts)) + max(len(clean_texts) - 1, 0)
        chunks = chunk_segments(
            segments,
            note_id,
            user_id,
            tokenizer=tokenizer,
        )
        if not chunks:
            empty_meetings.append(note_id)
            continue
        expected_end = sum(map(len, clean_texts)) + max(len(clean_texts) - 1, 0)
        if chunks[0]["char_start"] != 0 or chunks[-1]["char_end"] != expected_end:
            raise ValueError(f"incomplete chunk coverage for meeting {note_id}")
        for previous, current in zip(chunks, chunks[1:]):
            if current["char_start"] > previous["char_end"]:
                raise ValueError(f"gap between chunks for meeting {note_id}")
        for chunk in chunks:
            if chunk["chunk_id"] in chunk_ids:
                raise ValueError(f"duplicate generated chunk_id: {chunk['chunk_id']}")
            chunk_ids.add(chunk["chunk_id"])
            token_counts.append(int(chunk["token_count"]))
            char_counts.append(int(chunk["char_count"]))
        if insert_conn is not None:
            insert_conn.executemany(
                insert_sql,
                [
                    (
                        chunk["chunk_id"], chunk["note_id"], chunk["user_id"],
                        chunk["chunk_index"], chunk["speaker"], chunk["text"],
                        chunk["search_text"], chunk["char_count"], chunk["token_count"],
                        chunk["char_start"], chunk["char_end"], chunk["chunking_version"],
                    )
                    for chunk in chunks
                ],
            )
            insert_conn.executemany(
                fts_sql,
                [
                    (chunk["chunk_id"], chunk["note_id"], chunk["user_id"], chunk["search_text"])
                    for chunk in chunks
                ],
            )
        if meeting_index % 25 == 0 or meeting_index == len(raw_meetings):
            print(
                f"  chunking [{meeting_index}/{len(raw_meetings)}] "
                f"chunks={len(token_counts)} elapsed={time.time() - started:.1f}s",
                flush=True,
            )

    if empty_meetings:
        raise ValueError(f"meetings without usable transcript: {empty_meetings[:10]}")
    return {
        "meetings": len(raw_meetings),
        "chunks": len(token_counts),
        "raw_segment_chars": raw_chars,
        "transcript_chars_with_separators": transcript_chars,
        "chunk_chars_with_overlap": sum(char_counts),
        "overlap_expansion_ratio": round(sum(char_counts) / max(transcript_chars, 1), 6),
        "token_count": {
            "min": min(token_counts, default=0),
            "p50": _percentile(token_counts, 0.50),
            "p90": _percentile(token_counts, 0.90),
            "p95": _percentile(token_counts, 0.95),
            "p99": _percentile(token_counts, 0.99),
            "max": max(token_counts, default=0),
        },
        "char_count": {
            "min": min(char_counts, default=0),
            "p50": _percentile(char_counts, 0.50),
            "p95": _percentile(char_counts, 0.95),
            "max": max(char_counts, default=0),
        },
    }


def _db_chunk_stats(conn: sqlite3.Connection) -> dict[str, Any]:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(chunks)").fetchall()}
    min_tokens_sql = "MIN(token_count)" if "token_count" in columns else "NULL"
    max_tokens_sql = "MAX(token_count)" if "token_count" in columns else "NULL"
    row = conn.execute(
        f"""
        SELECT COUNT(*) AS chunks,
               COALESCE(SUM(char_count), 0) AS total_chars,
               MIN(char_count) AS min_chars,
               MAX(char_count) AS max_chars,
               {min_tokens_sql} AS min_tokens,
               {max_tokens_sql} AS max_tokens
        FROM chunks
        """
    ).fetchone()
    return dict(row)


def _stage_chunk_stats(
    conn: sqlite3.Connection,
    raw_meetings: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT token_count, char_count FROM chunks ORDER BY chunk_id"
    ).fetchall()
    token_counts = [int(row["token_count"]) for row in rows]
    char_counts = [int(row["char_count"]) for row in rows]
    raw_chars = 0
    transcript_chars = 0
    for meeting in raw_meetings.values():
        texts = [
            str(segment.get("text") or "").strip()
            for segment in (meeting.get("asr_segment") or [])
        ]
        texts = [text for text in texts if text]
        raw_chars += sum(map(len, texts))
        transcript_chars += sum(map(len, texts)) + max(len(texts) - 1, 0)
    return {
        "meetings": len(raw_meetings),
        "chunks": len(rows),
        "raw_segment_chars": raw_chars,
        "transcript_chars_with_separators": transcript_chars,
        "chunk_chars_with_overlap": sum(char_counts),
        "overlap_expansion_ratio": round(sum(char_counts) / max(transcript_chars, 1), 6),
        "token_count": {
            "min": min(token_counts, default=0),
            "p50": _percentile(token_counts, 0.50),
            "p90": _percentile(token_counts, 0.90),
            "p95": _percentile(token_counts, 0.95),
            "p99": _percentile(token_counts, 0.99),
            "max": max(token_counts, default=0),
        },
        "char_count": {
            "min": min(char_counts, default=0),
            "p50": _percentile(char_counts, 0.50),
            "p95": _percentile(char_counts, 0.95),
            "max": max(char_counts, default=0),
        },
    }


def _backup_database(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with _closing_connection(source) as src, _closing_connection(destination) as dst:
        src.backup(dst)


def _rebuild_stage_database(
    snapshot_db: Path,
    stage_db: Path,
    raw_meetings: dict[str, dict[str, Any]],
    expected_memory_hash: str,
    expected_structured_hash: str,
    expected_operational_hash: str,
) -> dict[str, Any]:
    shutil.copy2(snapshot_db, stage_db)
    conn = _connect(stage_db)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        ensure_schema_migrations(conn)
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM fts_chunks")
        conn.execute("DELETE FROM chunks")
        stats = _chunk_stats(raw_meetings, insert_conn=conn)

        # memory_fts is derived state. The source memories and structured knowledge
        # are intentionally retained byte-for-byte and never re-extracted here.
        conn.execute("DELETE FROM memory_fts")
        conn.execute(
            """
            INSERT INTO memory_fts (memory_id, user_id, subject, content)
            SELECT memory_id, user_id, COALESCE(subject, ''), content
            FROM memories WHERE status = 'active'
            ORDER BY memory_id
            """
        )
        conn.commit()

        validation = _validate_database(
            conn,
            expected_memory_hash=expected_memory_hash,
            expected_structured_hash=expected_structured_hash,
            expected_operational_hash=expected_operational_hash,
        )
        conn.execute("VACUUM")
        return {"chunk_stats": stats, "validation": validation}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _validate_database(
    conn: sqlite3.Connection,
    *,
    expected_memory_hash: str,
    expected_structured_hash: str,
    expected_operational_hash: str,
) -> dict[str, Any]:
    counts = _table_counts(conn)
    chunk_count = counts.get("chunks", 0)
    fts_count = counts.get("fts_chunks", 0)
    if chunk_count != fts_count:
        raise ValueError(f"chunk/FTS count mismatch: {chunk_count} != {fts_count}")
    # chunk_id is UNINDEXED inside the FTS5 table. A SQL JOIN here degrades to
    # an O(n^2) nested scan, so compare the two small ID sets in memory instead.
    chunk_ids = {
        str(row[0]) for row in conn.execute("SELECT chunk_id FROM chunks").fetchall()
    }
    fts_id_list = [
        str(row[0]) for row in conn.execute("SELECT chunk_id FROM fts_chunks").fetchall()
    ]
    fts_ids = set(fts_id_list)
    duplicate_fts = len(fts_id_list) - len(fts_ids)
    missing_fts = len(chunk_ids - fts_ids)
    orphan_fts = len(fts_ids - chunk_ids)
    if missing_fts or orphan_fts or duplicate_fts or len(chunk_ids) != chunk_count:
        raise ValueError(
            f"chunk/FTS ID mismatch: missing={missing_fts}, "
            f"orphan={orphan_fts}, duplicate_fts={duplicate_fts}"
        )
    discontinuous = conn.execute(
        """
        SELECT note_id FROM chunks GROUP BY note_id
        HAVING MIN(chunk_index) != 0 OR MAX(chunk_index) + 1 != COUNT(*)
        LIMIT 10
        """
    ).fetchall()
    if discontinuous:
        raise ValueError(f"non-contiguous chunk indexes: {[row[0] for row in discontinuous]}")
    missing_meeting_chunks = int(
        conn.execute(
            """
            SELECT COUNT(*) FROM meetings m
            WHERE NOT EXISTS (SELECT 1 FROM chunks c WHERE c.note_id = m.note_id)
            """
        ).fetchone()[0]
    )
    invalid_chunk_metadata = int(
        conn.execute(
            """
            SELECT COUNT(*) FROM chunks
            WHERE token_count IS NULL OR token_count <= 0
               OR char_start IS NULL OR char_start < 0
               OR char_end IS NULL OR char_end <= char_start
               OR char_count IS NULL OR char_count != LENGTH(text)
               OR char_count != char_end - char_start
            """
        ).fetchone()[0]
    )
    if missing_meeting_chunks or invalid_chunk_metadata:
        raise ValueError(
            "invalid chunk coverage/metadata: "
            f"meetings_without_chunks={missing_meeting_chunks}, "
            f"invalid_chunk_metadata={invalid_chunk_metadata}"
        )
    max_tokens = int(conn.execute("SELECT COALESCE(MAX(token_count), 0) FROM chunks").fetchone()[0])
    effective_max_seq_length = get_effective_max_seq_length()
    wrong_version = int(
        conn.execute(
            "SELECT COUNT(*) FROM chunks WHERE chunking_version IS NULL OR chunking_version != ?",
            (CHUNKING_VERSION,),
        ).fetchone()[0]
    )
    if max_tokens > effective_max_seq_length or wrong_version:
        raise ValueError(
            f"invalid chunks: max_tokens={max_tokens}, "
            f"effective_limit={effective_max_seq_length}, wrong_version={wrong_version}"
        )
    memory_inventory = _export_tables(conn, MEMORY_AUTHORITATIVE_TABLES)
    structured_inventory = _export_tables(conn, STRUCTURED_TABLES)
    operational_inventory = _export_tables(conn, OPERATIONAL_TABLES)
    if _canonical_hash(memory_inventory) != expected_memory_hash:
        raise ValueError("memory inventory changed during deterministic rebuild")
    if _canonical_hash(structured_inventory) != expected_structured_hash:
        raise ValueError("structured meeting knowledge changed during rebuild")
    if _canonical_hash(operational_inventory) != expected_operational_hash:
        raise ValueError("operational state changed during rebuild")
    active_memories = int(
        conn.execute("SELECT COUNT(*) FROM memories WHERE status='active'").fetchone()[0]
    )
    if counts.get("memory_fts", 0) != active_memories:
        raise ValueError("memory_fts does not match active memories")
    expected_memory_fts = [
        {
            "memory_id": str(row["memory_id"]),
            "user_id": row["user_id"],
            "subject": str(row["subject"] or ""),
            "content": str(row["content"]),
        }
        for row in conn.execute(
            """
            SELECT memory_id, user_id, subject, content
            FROM memories WHERE status='active' ORDER BY memory_id
            """
        ).fetchall()
    ]
    actual_memory_fts = [
        dict(row)
        for row in conn.execute(
            """
            SELECT memory_id, user_id, subject, content
            FROM memory_fts ORDER BY memory_id
            """
        ).fetchall()
    ]
    if _canonical_hash(actual_memory_fts) != _canonical_hash(expected_memory_fts):
        raise ValueError("memory_fts content does not match active memories")
    foreign_key_errors = [tuple(row) for row in conn.execute("PRAGMA foreign_key_check").fetchall()]
    if foreign_key_errors:
        raise ValueError(f"foreign key errors: {foreign_key_errors[:10]}")
    integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
    if integrity.lower() != "ok":
        raise ValueError(f"SQLite integrity_check failed: {integrity}")
    return {
        "counts": counts,
        "chunk_fts_id_parity": True,
        "all_meetings_have_chunks": True,
        "chunk_metadata_valid": True,
        "max_chunk_tokens": max_tokens,
        "effective_embedding_max_sequence_length": effective_max_seq_length,
        "chunking_version": CHUNKING_VERSION,
        "memory_hash_unchanged": True,
        "memory_fts_matches_active_memories": True,
        "structured_knowledge_hash_unchanged": True,
        "operational_state_hash_unchanged": True,
        "foreign_key_check": "ok",
        "integrity_check": "ok",
    }


def _worker_inventory_chroma(args: argparse.Namespace) -> int:
    import chromadb

    path = _project_path(args.worker_chroma_path)
    output_path = _project_path(args.worker_output)
    if not (
        output_path.name.startswith("chroma_inventory_")
        and output_path.suffix == ".json"
    ):
        raise ValueError("worker inventory output must be a chroma_inventory_*.json file")
    live_db = _project_path(DB_PATH)
    live_chroma = _project_path(CHROMA_PATH)
    if output_path == live_db:
        raise ValueError("worker inventory output must not overwrite live SQLite")
    if _is_within(output_path, path) or _is_within(output_path, live_chroma):
        raise ValueError("worker inventory output must stay outside the Chroma directory")
    result: dict[str, Any] = {"exists": path.exists(), "collection": args.collection}
    if not path.exists():
        _write_json(output_path, result)
        return 0
    client = chromadb.PersistentClient(path=str(path))
    try:
        collection = client.get_collection(args.collection)
    except Exception as exc:
        result.update(collection_exists=False, error=str(exc))
        _write_json(output_path, result)
        return 0
    count = collection.count()
    sample = collection.peek(limit=1) if count else {}
    embeddings = sample.get("embeddings") if isinstance(sample, dict) else None
    dimension = len(embeddings[0]) if embeddings is not None and len(embeddings) else None
    ids: list[str] = []
    for offset in range(0, count, 2000):
        ids_result = collection.get(
            limit=2000,
            offset=offset,
            include=["metadatas"],
        )
        ids.extend(str(item) for item in (ids_result.get("ids") or []))
    ids.sort()
    result.update(
        collection_exists=True,
        count=count,
        dimension=dimension,
        ids_sha256=_canonical_hash(ids),
    )
    _write_json(output_path, result)
    return 0


def _worker_build_chroma(args: argparse.Namespace) -> int:
    if int(args.batch_size) <= 0:
        raise ValueError("batch_size must be positive")
    db_path = _project_path(args.worker_db)
    chroma_path = _project_path(args.worker_chroma_path)
    output_path = _project_path(args.worker_output)
    live_db = _project_path(DB_PATH)
    live_chroma = _project_path(CHROMA_PATH)
    if db_path == live_db:
        raise ValueError("hidden vector worker refuses to use the live SQLite database")
    if _is_within(chroma_path, live_chroma) or _is_within(live_chroma, chroma_path):
        raise ValueError("hidden vector worker refuses to modify the live Chroma path")
    if chroma_path.parent != db_path.parent or output_path.parent != db_path.parent:
        raise ValueError("worker DB, Chroma, and output must share one staging directory")
    if output_path.name != "vector_manifest_v2.json":
        raise ValueError("worker build output must be vector_manifest_v2.json")
    if output_path == db_path or _is_within(output_path, chroma_path):
        raise ValueError("worker output must not overwrite staged SQLite or Chroma")
    args.worker_db = str(db_path)
    args.worker_chroma_path = str(chroma_path)
    args.worker_output = str(output_path)
    with _closing_connection(db_path) as conn:
        return _worker_build_chroma_with_connection(args, conn)


def _worker_build_chroma_with_connection(
    args: argparse.Namespace,
    conn: sqlite3.Connection,
) -> int:
    import chromadb
    from app.embed.encoder import embed

    chroma_path = Path(args.worker_chroma_path)
    output_path = Path(args.worker_output)
    chroma_path.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(path=str(chroma_path))
    total = int(conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
    if args.reuse_existing_chroma:
        collection = client.get_collection(args.collection)
        print(
            f"reusing staged Chroma collection: count={collection.count()}",
            flush=True,
        )
    else:
        try:
            client.delete_collection(args.collection)
        except Exception:
            pass
        collection = client.create_collection(
            name=args.collection,
            metadata={"hnsw:space": "cosine"},
        )
    expected_rows = {
        str(row["chunk_id"]): (
            str(row["note_id"]),
            str(row["user_id"] or ""),
            str(row["text"]),
        )
        for row in conn.execute(
            "SELECT chunk_id, note_id, user_id, text FROM chunks ORDER BY chunk_id"
        ).fetchall()
    }
    db_ids = list(expected_rows)
    done = 0
    started = time.time()
    if not args.reuse_existing_chroma:
        cursor = conn.execute(
            "SELECT chunk_id, note_id, user_id, text FROM chunks ORDER BY chunk_id"
        )
        while True:
            rows = cursor.fetchmany(args.batch_size)
            if not rows:
                break
            texts = [str(row["text"]) for row in rows]
            embeddings = embed(texts)
            if len(embeddings) != len(rows):
                raise ValueError("embedding row count mismatch")
            dimensions = {len(vector) for vector in embeddings}
            if dimensions != {EMBED_DIM}:
                raise ValueError(f"embedding dimension mismatch: expected {EMBED_DIM}, got {dimensions}")
            for vector in embeddings:
                if not all(math.isfinite(float(value)) for value in vector):
                    raise ValueError("embedding contains a non-finite value")
                norm = math.sqrt(sum(float(value) * float(value) for value in vector))
                if not 0.99 <= norm <= 1.01:
                    raise ValueError(f"embedding is not normalized: norm={norm}")
            ids = [str(row["chunk_id"]) for row in rows]
            collection.add(
                ids=ids,
                embeddings=embeddings,
                documents=texts,
                metadatas=[
                    {
                        "chunk_id": str(row["chunk_id"]),
                        "note_id": str(row["note_id"]),
                        "user_id": str(row["user_id"] or ""),
                        "chunking_version": CHUNKING_VERSION,
                    }
                    for row in rows
                ],
            )
            done += len(rows)
            elapsed = time.time() - started
            speed = done / elapsed if elapsed else 0
            eta = (total - done) / speed if speed else 0
            print(
                f"  vectors [{done}/{total}] {done / max(total, 1) * 100:.1f}% "
                f"speed={speed:.1f}/s eta={eta:.0f}s",
                flush=True,
            )
    chroma_count = collection.count()
    if chroma_count != total:
        raise ValueError(f"Chroma count mismatch: {chroma_count} != {total}")
    sample = collection.peek(limit=1) if chroma_count else {}
    sample_embeddings = sample.get("embeddings") if isinstance(sample, dict) else None
    actual_dimension = (
        len(sample_embeddings[0])
        if sample_embeddings is not None and len(sample_embeddings)
        else None
    )
    if actual_dimension != EMBED_DIM:
        raise ValueError(
            f"Chroma dimension mismatch: expected {EMBED_DIM}, got {actual_dimension}"
        )
    chroma_ids: list[str] = []
    metadata_versions: set[str] = set()
    page_size = 2000
    for offset in range(0, chroma_count, page_size):
        chroma_result = collection.get(
            limit=page_size,
            offset=offset,
            include=["metadatas", "documents"],
        )
        page_ids = [str(item) for item in chroma_result.get("ids") or []]
        chroma_ids.extend(page_ids)
        page_metadatas = chroma_result.get("metadatas") or []
        page_documents = chroma_result.get("documents") or []
        if not (len(page_ids) == len(page_metadatas) == len(page_documents)):
            raise ValueError("Chroma paginated result lengths do not match")
        metadata_versions.update(
            str(meta.get("chunking_version")) for meta in page_metadatas
        )
        for chunk_id, metadata, document in zip(
            page_ids,
            page_metadatas,
            page_documents,
        ):
            expected = expected_rows.get(chunk_id)
            actual = (
                str(metadata.get("note_id")),
                str(metadata.get("user_id") or ""),
                str(document),
            )
            if expected != actual:
                raise ValueError(f"Chroma metadata/document mismatch for {chunk_id}")
    if set(chroma_ids) != set(db_ids):
        raise ValueError("SQLite/Chroma ID set mismatch")
    if metadata_versions != {CHUNKING_VERSION}:
        raise ValueError(f"unexpected Chroma metadata versions: {metadata_versions}")
    elapsed_seconds = round(time.time() - started, 3)
    result = {
        "count": chroma_count,
        "dimension": actual_dimension,
        "collection": args.collection,
        "chunking_version": CHUNKING_VERSION,
        "sqlite_chroma_id_parity": True,
        "ids_sha256": _canonical_hash(sorted(db_ids)),
        "reused_existing_staging": bool(args.reuse_existing_chroma),
    }
    if args.reuse_existing_chroma:
        result["validation_elapsed_seconds"] = elapsed_seconds
        result["embedding_elapsed_seconds"] = None
    else:
        result["embedding_and_validation_elapsed_seconds"] = elapsed_seconds
    _write_json(output_path, result)
    print(f"vector staging complete: {result}", flush=True)
    return 0


def _run_worker(*arguments: str) -> None:
    subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), *arguments],
        cwd=str(PROJECT_ROOT),
        check=True,
    )


def _evaluation_inventory() -> list[dict[str, Any]]:
    dataset_dir = PROJECT_ROOT / "algorithm_lab" / "datasets"
    result = []
    for path in sorted(dataset_dir.glob("*.jsonl")):
        rows = 0
        labels = 0
        with path.open(encoding="utf-8") as handle:
            for line in handle:
                if not line.strip():
                    continue
                rows += 1
                try:
                    labels += len(json.loads(line).get("relevant_chunk_ids") or [])
                except json.JSONDecodeError:
                    pass
        if labels:
            result.append(
                {
                    "path": str(path.relative_to(PROJECT_ROOT)),
                    "rows": rows,
                    "relevant_chunk_labels": labels,
                    "compatible_chunking_version": "v1_only_until_remapped",
                }
            )
    return result


def _activate(
    *,
    live_db: Path,
    stage_db: Path,
    live_chroma: Path,
    stage_chroma: Path,
    backup_dir: Path,
) -> dict[str, str]:
    for path in (live_db, stage_db, live_chroma, stage_chroma, backup_dir):
        _project_path(path)
    _validate_path_layout(
        db_path=live_db,
        chroma_path=live_chroma,
        backup_dir=backup_dir,
    )
    if not _is_within(stage_db, backup_dir) or not _is_within(stage_chroma, backup_dir):
        raise ValueError("staged SQLite and Chroma paths must be inside the backup directory")
    old_db = backup_dir / "meetagent_live_before_swap.db"
    old_chroma = backup_dir / "chroma_before"
    failed_db = backup_dir / "meetagent_v2_failed.db"
    failed_chroma = backup_dir / "chroma_v2_failed"
    activation_paths = (
        live_db,
        stage_db,
        live_chroma,
        stage_chroma,
        old_db,
        old_chroma,
        failed_db,
        failed_chroma,
    )
    if len({str(path.resolve()) for path in activation_paths}) != len(activation_paths):
        raise ValueError("activation paths must all be distinct")
    if old_db.exists() or old_chroma.exists():
        raise FileExistsError("activation backup target already exists")

    db_live_is_new = False
    chroma_live_is_new = False
    try:
        os.replace(live_db, old_db)
        os.replace(stage_db, live_db)
        db_live_is_new = True

        if live_chroma.exists():
            os.replace(live_chroma, old_chroma)
        os.replace(stage_chroma, live_chroma)
        chroma_live_is_new = True
    except Exception:
        if chroma_live_is_new and live_chroma.exists():
            os.replace(live_chroma, failed_chroma)
        if old_chroma.exists() and not live_chroma.exists():
            os.replace(old_chroma, live_chroma)
        if db_live_is_new and live_db.exists():
            os.replace(live_db, failed_db)
        if old_db.exists() and not live_db.exists():
            os.replace(old_db, live_db)
        raise
    return {
        "sqlite_before": str(old_db),
        "chroma_before": str(old_chroma) if old_chroma.exists() else "not_present",
    }


def _rollback_activation(*, live_db: Path, live_chroma: Path, backup_dir: Path) -> None:
    old_db = backup_dir / "meetagent_live_before_swap.db"
    old_chroma = backup_dir / "chroma_before"
    failed_db = backup_dir / "meetagent_v2_failed_after_validation.db"
    failed_chroma = backup_dir / "chroma_v2_failed_after_validation"
    if live_chroma.exists():
        os.replace(live_chroma, failed_chroma)
    if old_chroma.exists():
        os.replace(old_chroma, live_chroma)
    if live_db.exists():
        os.replace(live_db, failed_db)
    if old_db.exists():
        os.replace(old_db, live_db)


def _complete_staged_rebuild(
    *,
    args: argparse.Namespace,
    backup_dir: Path,
    db_path: Path,
    chroma_path: Path,
    stage_db: Path,
    stage_chroma: Path,
    stage_result: dict[str, Any],
    memory_hash: str,
    structured_hash: str,
    operational_hash: str,
    db_hash_before: str,
    chroma_fingerprint_before: dict[str, Any],
) -> int:
    vector_manifest_path = backup_dir / "vector_manifest_v2.json"
    _run_worker(
        "--worker-build-chroma",
        "--worker-db", str(stage_db),
        "--worker-chroma-path", str(stage_chroma),
        "--worker-output", str(vector_manifest_path),
        "--collection", CHROMA_COLLECTION,
        "--batch-size", str(args.batch_size),
        *(["--reuse-existing-chroma"] if args.reuse_staged_chroma else []),
    )
    vector_result = json.loads(vector_manifest_path.read_text(encoding="utf-8"))

    staged_manifest = json.loads(
        (backup_dir / "manifest_before.json").read_text(encoding="utf-8")
    )
    if staged_manifest.get("target_config") != _target_config():
        raise RuntimeError("pipeline configuration or source code changed during staging")
    if staged_manifest.get("model") != _model_manifest():
        raise RuntimeError("embedding/tokenizer model or dependencies changed during staging")
    if _sha256_file(db_path) != db_hash_before:
        raise RuntimeError("live SQLite changed during staging; aborting activation")
    _assert_no_sqlite_sidecars(db_path)
    if _tree_fingerprint(chroma_path) != chroma_fingerprint_before:
        raise RuntimeError("live Chroma changed during staging; aborting activation")

    activation = _activate(
        live_db=db_path,
        stage_db=stage_db,
        live_chroma=chroma_path,
        stage_chroma=stage_chroma,
        backup_dir=backup_dir,
    )
    print("staging activated; running final validation", flush=True)

    try:
        with _closing_connection(db_path) as conn:
            final_validation = _validate_database(
                conn,
                expected_memory_hash=memory_hash,
                expected_structured_hash=structured_hash,
                expected_operational_hash=operational_hash,
            )
            final_chunk_stats = _db_chunk_stats(conn)
        final_chroma_inventory_path = backup_dir / "chroma_inventory_after.json"
        _run_worker(
            "--worker-inventory-chroma",
            "--worker-chroma-path", str(chroma_path),
            "--worker-output", str(final_chroma_inventory_path),
            "--collection", CHROMA_COLLECTION,
        )
        final_chroma = json.loads(final_chroma_inventory_path.read_text(encoding="utf-8"))
        if final_chroma.get("count") != final_validation["counts"]["chunks"]:
            raise ValueError("final live SQLite/Chroma count mismatch")
        if final_chroma.get("dimension") != EMBED_DIM:
            raise ValueError("final live Chroma dimension mismatch")
        if final_chroma.get("ids_sha256") != vector_result.get("ids_sha256"):
            raise ValueError("final live Chroma ID hash mismatch")
    except Exception:
        _rollback_activation(live_db=db_path, live_chroma=chroma_path, backup_dir=backup_dir)
        raise

    final_manifest = {
        "completed_at": datetime.now().astimezone().isoformat(),
        "backup_dir": str(backup_dir),
        "activation": activation,
        "sqlite": final_validation,
        "chunk_stats": stage_result["chunk_stats"],
        "database_chunk_summary": final_chunk_stats,
        "chroma": final_chroma,
        "vector_build": vector_result,
        "memory_policy": {
            "source_memories_preserved_exactly": True,
            "memory_fts_rebuilt_from_active_memories": True,
            "structured_meeting_knowledge_preserved_exactly": True,
            "operational_state_preserved_exactly": True,
        },
        "evaluation_warning": (
            "Existing relevant_chunk_ids are chunking-v1 labels and must be remapped "
            "before evaluating the v2 index."
        ),
    }
    _write_json(backup_dir / "manifest_after.json", final_manifest)
    print(json.dumps(final_manifest, ensure_ascii=False, indent=2), flush=True)
    return 0


def _resume_staged_rebuild(
    *,
    args: argparse.Namespace,
    backup_dir: Path,
    db_path: Path,
    chroma_path: Path,
    raw_meetings: dict[str, dict[str, Any]],
    source_files: list[dict[str, Any]],
    memory_hash: str,
    structured_hash: str,
    operational_hash: str,
) -> int:
    manifest_path = backup_dir / "manifest_before.json"
    sqlite_stage_manifest_path = backup_dir / "sqlite_stage_manifest.json"
    stage_db = backup_dir / "meetagent_v2_staging.db"
    stage_chroma = backup_dir / "chroma_v2_staging"
    if not manifest_path.exists() or not sqlite_stage_manifest_path.exists() or not stage_db.exists():
        raise FileNotFoundError(
            "resume directory lacks manifest_before.json, sqlite_stage_manifest.json, "
            "or staged SQLite"
        )
    _assert_no_sqlite_sidecars(stage_db)
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    sqlite_stage_manifest = json.loads(
        sqlite_stage_manifest_path.read_text(encoding="utf-8")
    )
    if _sha256_file(stage_db) != sqlite_stage_manifest.get("database_sha256"):
        raise ValueError("staged SQLite content changed since it was validated")
    if manifest.get("target_config") != _target_config():
        raise ValueError("staging configuration or chunker source differs from current code")
    current_model = _model_manifest()
    if manifest.get("model") != current_model:
        raise ValueError("embedding/tokenizer model or dependency state changed since staging began")
    if manifest.get("sources") != source_files:
        raise ValueError("raw source files changed since staging began")
    if manifest.get("memory_inventory_sha256") != memory_hash:
        raise ValueError("live authoritative memory changed since staging began")
    if manifest.get("structured_knowledge_sha256") != structured_hash:
        raise ValueError("live structured knowledge changed since staging began")
    if manifest.get("operational_state_sha256") != operational_hash:
        raise ValueError("live operational state changed since staging began")

    manifest_database = manifest.get("database") or {}
    manifest_chroma = manifest.get("chroma") or {}
    if Path(str(manifest_database.get("live_path", ""))).resolve() != db_path:
        raise ValueError("live SQLite path differs from the staged manifest")
    if Path(str(manifest_chroma.get("live_path", ""))).resolve() != chroma_path:
        raise ValueError("live Chroma path differs from the staged manifest")
    if _sha256_file(db_path) != manifest_database.get("live_sha256"):
        raise ValueError("live SQLite changed since staging began")
    if _tree_fingerprint(chroma_path) != manifest_chroma.get("tree_fingerprint"):
        raise ValueError("live Chroma changed since staging began")

    print(f"resuming validated staging from {backup_dir}", flush=True)
    with _closing_connection(stage_db) as conn:
        validation = _validate_database(
            conn,
            expected_memory_hash=memory_hash,
            expected_structured_hash=structured_hash,
            expected_operational_hash=operational_hash,
        )
        stats = _stage_chunk_stats(conn, raw_meetings)
    stage_result = {
        "chunk_stats": stats,
        "validation": validation,
        "database_sha256": sqlite_stage_manifest["database_sha256"],
        "resumed": True,
    }
    _write_json(sqlite_stage_manifest_path, stage_result)
    print("resumed SQLite staging validated", flush=True)
    return _complete_staged_rebuild(
        args=args,
        backup_dir=backup_dir,
        db_path=db_path,
        chroma_path=chroma_path,
        stage_db=stage_db,
        stage_chroma=stage_chroma,
        stage_result=stage_result,
        memory_hash=memory_hash,
        structured_hash=structured_hash,
        operational_hash=operational_hash,
        db_hash_before=str(manifest["database"]["live_sha256"]),
        chroma_fingerprint_before=manifest["chroma"]["tree_fingerprint"],
    )


def _main(args: argparse.Namespace) -> int:
    if args.resume_backup_dir and args.backup_dir:
        raise ValueError("--resume-backup-dir and --backup-dir are mutually exclusive")
    if args.reuse_staged_chroma and not args.resume_backup_dir:
        raise ValueError("--reuse-staged-chroma requires --resume-backup-dir")
    db_path = _project_path(DB_PATH)
    chroma_path = _project_path(CHROMA_PATH)
    data_dir = _project_path(args.data_dir)
    _validate_path_layout(db_path=db_path, chroma_path=chroma_path)
    if not db_path.exists():
        raise FileNotFoundError(db_path)
    _assert_no_sqlite_sidecars(db_path)

    raw_meetings, source_files = _load_sources(data_dir)
    with _closing_connection(db_path) as conn:
        db_rows = _validate_source_parity(conn, raw_meetings)
        before_counts = _table_counts(conn)
        memory_before = _export_tables(conn, MEMORY_TABLES)
        authoritative_memory_before = _export_tables(conn, MEMORY_AUTHORITATIVE_TABLES)
        structured_before = _export_tables(conn, STRUCTURED_TABLES)
        operational_before = _export_tables(conn, OPERATIONAL_TABLES)
        old_chunk_stats = _db_chunk_stats(conn)
    memory_hash = _canonical_hash(authoritative_memory_before)
    structured_hash = _canonical_hash(structured_before)
    operational_hash = _canonical_hash(operational_before)

    print(
        f"preflight ok: meetings={len(db_rows)}, old_chunks={before_counts.get('chunks', 0)}, "
        f"memories={before_counts.get('memories', 0)}",
        flush=True,
    )
    if args.dry_run:
        stats = _chunk_stats(raw_meetings)
        print(json.dumps(stats, ensure_ascii=False, indent=2))
        return 0
    if not args.yes:
        raise SystemExit("refusing to rebuild without --yes; use --dry-run for a read-only preview")
    if args.resume_backup_dir:
        resume_backup_dir = _project_path(args.resume_backup_dir)
        _validate_path_layout(
            db_path=db_path,
            chroma_path=chroma_path,
            backup_dir=resume_backup_dir,
        )
        return _resume_staged_rebuild(
            args=args,
            backup_dir=resume_backup_dir,
            db_path=db_path,
            chroma_path=chroma_path,
            raw_meetings=raw_meetings,
            source_files=source_files,
            memory_hash=memory_hash,
            structured_hash=structured_hash,
            operational_hash=operational_hash,
        )

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = _project_path(args.backup_dir or f"data/backups/rebuild_{timestamp}")
    _validate_path_layout(
        db_path=db_path,
        chroma_path=chroma_path,
        backup_dir=backup_dir,
    )
    snapshot_db = backup_dir / "meetagent_before.db"
    stage_db = backup_dir / "meetagent_v2_staging.db"
    stage_chroma = backup_dir / "chroma_v2_staging"
    chroma_before_inventory_path = backup_dir / "chroma_inventory_before.json"
    disk_free = shutil.disk_usage(db_path.parent).free
    old_chroma_bytes = _tree_size(chroma_path)
    estimated_required = db_path.stat().st_size * 2 + old_chroma_bytes * 4
    if disk_free < estimated_required:
        raise RuntimeError(
            f"insufficient disk space: free={disk_free}, estimated_required={estimated_required}"
        )
    backup_dir.mkdir(parents=True, exist_ok=False)

    print(f"backup directory: {backup_dir}", flush=True)
    _backup_database(db_path, snapshot_db)
    db_hash_after_backup = _sha256_file(db_path)
    _run_worker(
        "--worker-inventory-chroma",
        "--worker-chroma-path", str(chroma_path),
        "--worker-output", str(chroma_before_inventory_path),
        "--collection", CHROMA_COLLECTION,
    )
    chroma_inventory_before = json.loads(chroma_before_inventory_path.read_text(encoding="utf-8"))
    chroma_fingerprint_before = _tree_fingerprint(chroma_path)

    _write_json(backup_dir / "memory_inventory_before.json", memory_before)
    _write_json(backup_dir / "structured_knowledge_before.json", structured_before)
    _write_json(backup_dir / "operational_state_before.json", operational_before)
    manifest_before = {
        "created_at": datetime.now().astimezone().isoformat(),
        "project_root": str(PROJECT_ROOT),
        "database": {
            "live_path": str(db_path),
            "snapshot_path": str(snapshot_db),
            "live_sha256": db_hash_after_backup,
            "counts": before_counts,
            "chunk_stats": old_chunk_stats,
        },
        "chroma": {
            "live_path": str(chroma_path),
            "collection": CHROMA_COLLECTION,
            "inventory": chroma_inventory_before,
            "tree_fingerprint": chroma_fingerprint_before,
        },
        "memory_inventory_sha256": memory_hash,
        "memory_fts_before_sha256": _canonical_hash(memory_before.get("memory_fts", [])),
        "structured_knowledge_sha256": structured_hash,
        "operational_state_sha256": operational_hash,
        "disk_preflight": {
            "free_bytes": disk_free,
            "estimated_required_bytes": estimated_required,
        },
        "sources": source_files,
        "model": _model_manifest(),
        "target_config": _target_config(),
        "evaluation_datasets": _evaluation_inventory(),
    }
    _write_json(backup_dir / "manifest_before.json", manifest_before)
    print("SQLite snapshot and memory/knowledge inventories verified", flush=True)

    stage_result = _rebuild_stage_database(
        snapshot_db,
        stage_db,
        raw_meetings,
        memory_hash,
        structured_hash,
        operational_hash,
    )
    stage_result["database_sha256"] = _sha256_file(stage_db)
    _write_json(backup_dir / "sqlite_stage_manifest.json", stage_result)
    print("SQLite chunks, FTS, and memory_fts staging validated", flush=True)
    return _complete_staged_rebuild(
        args=args,
        backup_dir=backup_dir,
        db_path=db_path,
        chroma_path=chroma_path,
        stage_db=stage_db,
        stage_chroma=stage_chroma,
        stage_result=stage_result,
        memory_hash=memory_hash,
        structured_hash=structured_hash,
        operational_hash=operational_hash,
        db_hash_before=db_hash_after_backup,
        chroma_fingerprint_before=chroma_fingerprint_before,
    )


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", default="test_meetingdata")
    parser.add_argument("--batch-size", type=_positive_int, default=128)
    parser.add_argument("--backup-dir", default=None)
    parser.add_argument(
        "--resume-backup-dir",
        default=None,
        help="resume a validated staging run without regenerating chunks",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--yes", action="store_true", help="authorize staged activation")
    parser.add_argument(
        "--reuse-staged-chroma",
        action="store_true",
        help="validate and activate an already complete staged Chroma collection",
    )
    parser.add_argument("--worker-build-chroma", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--worker-inventory-chroma", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--worker-db", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--worker-chroma-path", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--worker-output", default=None, help=argparse.SUPPRESS)
    parser.add_argument("--reuse-existing-chroma", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--collection", default=CHROMA_COLLECTION, help=argparse.SUPPRESS)
    return parser


if __name__ == "__main__":
    parsed = _parser().parse_args()
    if parsed.worker_inventory_chroma:
        raise SystemExit(_worker_inventory_chroma(parsed))
    if parsed.worker_build_chroma:
        raise SystemExit(_worker_build_chroma(parsed))
    if parsed.dry_run:
        raise SystemExit(_main(parsed))
    with rebuild_maintenance_window():
        raise SystemExit(_main(parsed))
