# -*- coding: utf-8 -*-
from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

import jieba

from app.config import (
    CHUNK_OVERLAP_TOKENS,
    CHUNK_SIZE_TOKENS,
    CHUNK_TARGET_TOKENS,
    CHUNK_TOKENIZER_MODEL,
    CHUNKING_VERSION,
    EMBED_MAX_SEQ_LENGTH,
    PROJECT_ROOT,
)


def tokenize(text: str) -> str:
    return " ".join(jieba.cut(text))


@lru_cache(maxsize=1)
def get_chunk_tokenizer():
    """Load the embedding tokenizer without loading the embedding model."""
    from transformers import AutoTokenizer

    model_path = Path(CHUNK_TOKENIZER_MODEL)
    if not model_path.is_absolute() and (PROJECT_ROOT / model_path).exists():
        model_path = PROJECT_ROOT / model_path
    model_name_or_path = str(model_path) if model_path.exists() else CHUNK_TOKENIZER_MODEL
    return AutoTokenizer.from_pretrained(
        model_name_or_path,
        local_files_only=model_path.exists(),
        trust_remote_code=True,
        use_fast=True,
    )


def get_effective_max_seq_length(tokenizer: Optional[Any] = None) -> int:
    tokenizer = tokenizer or get_chunk_tokenizer()
    configured = int(EMBED_MAX_SEQ_LENGTH)
    if configured <= 0:
        raise ValueError("EMBED_MAX_SEQ_LENGTH must be positive")
    native = int(getattr(tokenizer, "model_max_length", 0) or 0)
    # Hugging Face uses very large sentinel values when no native limit is known.
    if 0 < native < 1_000_000:
        return min(configured, native)
    return configured


def _validate_window(
    target_tokens: int,
    chunk_size_tokens: int,
    overlap_tokens: int,
    special_tokens: int,
    effective_max_seq_length: int,
) -> None:
    if effective_max_seq_length <= 0:
        raise ValueError("effective_max_seq_length must be positive")
    max_content_tokens = max(effective_max_seq_length - special_tokens, 1)
    if chunk_size_tokens <= 0:
        raise ValueError("chunk_size_tokens must be positive")
    if target_tokens <= 0 or target_tokens > chunk_size_tokens:
        raise ValueError("target_tokens must be positive and no larger than chunk_size_tokens")
    if chunk_size_tokens > max_content_tokens:
        raise ValueError(
            f"chunk_size_tokens={chunk_size_tokens} exceeds embedding content limit "
            f"{max_content_tokens}"
        )
    if overlap_tokens < 0 or overlap_tokens >= target_tokens:
        raise ValueError("overlap_tokens must be non-negative and smaller than target_tokens")


def _build_transcript(segments: List[Dict]) -> tuple[str, list[tuple[int, int, str]]]:
    parts: list[str] = []
    speaker_spans: list[tuple[int, int, str]] = []
    cursor = 0
    for seg in segments:
        speaker = str(seg.get("speaker") or "").strip()
        text = str(seg.get("text") or "").strip()
        if not text:
            continue
        if parts:
            parts.append("\n")
            cursor += 1
        start = cursor
        parts.append(text)
        cursor += len(text)
        speaker_spans.append((start, cursor, speaker))
    return "".join(parts), speaker_spans


def _speakers_for_window(
    speaker_spans: list[tuple[int, int, str]],
    char_start: int,
    char_end: int,
) -> list[str]:
    speakers = [
        speaker
        for start, end, speaker in speaker_spans
        if speaker and start < char_end and end > char_start
    ]
    return list(dict.fromkeys(speakers))


def chunk_segments(
    segments: List[Dict],
    note_id: str,
    user_id: str,
    *,
    tokenizer: Optional[Any] = None,
    target_tokens: int = CHUNK_TARGET_TOKENS,
    chunk_size_tokens: int = CHUNK_SIZE_TOKENS,
    overlap_tokens: int = CHUNK_OVERLAP_TOKENS,
    chunking_version: str = CHUNKING_VERSION,
) -> List[Dict]:
    """Split a transcript into overlapping windows that fit the embedding model.

    `chunk_size_tokens` counts content tokens only. The validation reserves the
    tokenizer's actual special-token count, and each final substring is encoded
    once more so the persisted token count matches the embedding input exactly.
    """
    target_tokens = int(target_tokens)
    chunk_size_tokens = int(chunk_size_tokens)
    overlap_tokens = int(overlap_tokens)

    transcript, speaker_spans = _build_transcript(segments)
    if not transcript:
        return []

    tokenizer = tokenizer or get_chunk_tokenizer()
    effective_max_seq_length = get_effective_max_seq_length(tokenizer)
    special_tokens = int(tokenizer.num_special_tokens_to_add(pair=False))
    _validate_window(
        target_tokens,
        chunk_size_tokens,
        overlap_tokens,
        special_tokens,
        effective_max_seq_length,
    )
    encoded = tokenizer(
        transcript,
        add_special_tokens=False,
        return_offsets_mapping=True,
        truncation=False,
        verbose=False,
    )
    offsets = [tuple(offset) for offset in encoded.get("offset_mapping") or []]
    if not offsets:
        return []

    chunks: list[dict] = []
    token_start = 0
    while token_start < len(offsets):
        hard_end = min(token_start + chunk_size_tokens, len(offsets))
        target_end = min(token_start + target_tokens, hard_end)
        token_end = _choose_sentence_boundary(
            transcript,
            offsets,
            token_start=token_start,
            target_end=target_end,
            hard_end=hard_end,
        )
        char_start = offsets[token_start][0]
        char_end = offsets[token_end - 1][1]
        if char_end <= char_start:
            raise ValueError("tokenizer returned invalid offset mapping")
        text = transcript[char_start:char_end]
        actual_token_count = len(
            tokenizer(
                text,
                add_special_tokens=True,
                truncation=False,
                verbose=False,
            )["input_ids"]
        )
        if actual_token_count > effective_max_seq_length:
            raise ValueError(
                f"final chunk exceeds embedding limit: {actual_token_count} > "
                f"{effective_max_seq_length}"
            )
        speakers = _speakers_for_window(speaker_spans, char_start, char_end)
        chunks.append(
            _make_chunk(
                text=text,
                speakers=speakers,
                note_id=note_id,
                user_id=user_id,
                index=len(chunks),
                token_count=actual_token_count,
                char_start=char_start,
                char_end=char_end,
                chunking_version=chunking_version,
            )
        )
        if token_end >= len(offsets):
            break
        token_start = max(token_end - overlap_tokens, token_start + 1)
    return chunks


_SENTENCE_ENDINGS = frozenset("。！？!?；;\n")


def _choose_sentence_boundary(
    transcript: str,
    offsets: list[tuple[int, int]],
    *,
    token_start: int,
    target_end: int,
    hard_end: int,
) -> int:
    """Prefer a nearby sentence ending while always respecting the hard limit."""
    if hard_end >= len(offsets):
        return hard_end
    minimum_end = min(
        target_end,
        token_start + max(int((target_end - token_start) * 0.75), 1),
    )

    def is_boundary(token_end: int) -> bool:
        char_end = offsets[token_end - 1][1]
        return char_end > 0 and transcript[char_end - 1] in _SENTENCE_ENDINGS

    for candidate in range(target_end, minimum_end - 1, -1):
        if is_boundary(candidate):
            return candidate
    for candidate in range(target_end + 1, hard_end + 1):
        if is_boundary(candidate):
            return candidate
    return hard_end


def _make_chunk(
    *,
    text: str,
    speakers: list[str],
    note_id: str,
    user_id: str,
    index: int,
    token_count: int,
    char_start: int,
    char_end: int,
    chunking_version: str,
) -> Dict:
    return {
        "chunk_id": f"{note_id}:{chunking_version}:{index:05d}",
        "note_id": note_id,
        "user_id": user_id,
        "chunk_index": index,
        "speaker": ",".join(speakers),
        "text": text,
        "search_text": tokenize(text),
        "char_count": len(text),
        "token_count": token_count,
        "char_start": char_start,
        "char_end": char_end,
        "chunking_version": chunking_version,
    }
