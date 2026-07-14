# -*- coding: utf-8 -*-
"""Cross-encoder reranking helpers for retrieval experiments."""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Callable, Sequence


DEFAULT_RERANKER_MODEL = os.environ.get(
    "RETRIEVAL_RERANKER_MODEL",
    "models/BAAI/bge-reranker-base",
)

RerankFn = Callable[[str, list[dict]], Sequence[float]]


def _resolve_model_path(model_name_or_path: str) -> tuple[str, bool]:
    value = str(model_name_or_path or "").strip()
    if not value:
        raise ValueError("reranker model must not be empty")

    path = Path(value)
    if not path.is_absolute():
        project_root = Path(__file__).resolve().parent.parent
        project_path = project_root / path
        if project_path.exists():
            path = project_path
    if path.exists():
        return str(path.resolve()), True
    return value, False


@lru_cache(maxsize=4)
def _load_cross_encoder(
    model_name_or_path: str,
    max_length: int,
    device: str,
):
    from sentence_transformers import CrossEncoder

    resolved_model, is_local = _resolve_model_path(model_name_or_path)
    print(f"Loading retrieval reranker: {resolved_model}")
    return CrossEncoder(
        resolved_model,
        max_length=max_length,
        device=device or None,
        local_files_only=is_local,
    )


def _passage_text(hit: dict) -> str:
    parts = [
        str(hit.get("title") or "").strip(),
        str(hit.get("speaker") or "").strip(),
        str(hit.get("text") or "").strip(),
    ]
    return "\n".join(part for part in parts if part)


def _as_float_scores(raw_scores) -> list[float]:
    values = raw_scores.tolist() if hasattr(raw_scores, "tolist") else list(raw_scores)
    scores: list[float] = []
    for value in values:
        while isinstance(value, (list, tuple)) and len(value) == 1:
            value = value[0]
        scores.append(float(value))
    return scores


def build_cross_encoder_scorer(
    model_name_or_path: str = DEFAULT_RERANKER_MODEL,
    batch_size: int = 16,
    max_length: int = 512,
    device: str = "",
) -> RerankFn:
    if batch_size <= 0:
        raise ValueError("reranker batch_size must be positive")
    if max_length <= 0:
        raise ValueError("reranker max_length must be positive")

    def score(question: str, hits: list[dict]) -> list[float]:
        from torch import nn

        if not hits:
            return []
        model = _load_cross_encoder(model_name_or_path, max_length, device)
        pairs = [(question, _passage_text(hit)) for hit in hits]
        raw_scores = model.predict(
            pairs,
            batch_size=batch_size,
            show_progress_bar=False,
            # BGE documents ranking with raw classification logits. The
            # CrossEncoder default sigmoid compresses one-label outputs.
            activation_fn=nn.Identity(),
            convert_to_numpy=True,
        )
        return _as_float_scores(raw_scores)

    return score
