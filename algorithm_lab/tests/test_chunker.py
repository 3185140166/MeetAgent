# -*- coding: utf-8 -*-
from __future__ import annotations

import unittest
from types import SimpleNamespace

from app.ingest.chunker import (
    chunk_segments,
    get_chunk_tokenizer,
    get_effective_max_seq_length,
)


class ChunkerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tokenizer = get_chunk_tokenizer()

    def test_long_single_segment_is_split_within_model_limit(self):
        text = "这是一个用于验证分块边界的长句。" * 400
        chunks = chunk_segments(
            [{"speaker": "讲者A", "text": text}],
            "note-1",
            "user-1",
            tokenizer=self.tokenizer,
            chunk_size_tokens=448,
            overlap_tokens=64,
        )

        self.assertGreater(len(chunks), 1)
        effective_limit = get_effective_max_seq_length(self.tokenizer)
        self.assertTrue(all(chunk["token_count"] <= effective_limit for chunk in chunks))
        self.assertTrue(all(chunk["chunk_id"].startswith("note-1:v2:") for chunk in chunks))
        self.assertTrue(all(chunk["speaker"] == "讲者A" for chunk in chunks))
        self.assertEqual([chunk["chunk_index"] for chunk in chunks], list(range(len(chunks))))
        for chunk in chunks:
            actual = self.tokenizer(chunk["text"], add_special_tokens=True)["input_ids"]
            self.assertEqual(chunk["token_count"], len(actual))

    def test_prefers_sentence_boundary_near_target(self):
        chunks = chunk_segments(
            [{"speaker": "讲者A", "text": "甲" * 350 + "。" + "乙" * 350 + "。"}],
            "note-sentence",
            "user-1",
            tokenizer=self.tokenizer,
            target_tokens=384,
            chunk_size_tokens=448,
            overlap_tokens=64,
        )

        self.assertGreater(len(chunks), 1)
        self.assertTrue(chunks[0]["text"].endswith("。"))

    def test_persisted_count_matches_final_mixed_text_encoding(self):
        text = ("MeetAgent-v2 API tokenization 2026，中文与English混排。" * 180)
        chunks = chunk_segments(
            [{"speaker": "A", "text": text}],
            "note-mixed",
            "user-1",
            tokenizer=self.tokenizer,
            target_tokens=384,
            chunk_size_tokens=448,
            overlap_tokens=64,
        )

        for chunk in chunks:
            actual = self.tokenizer(chunk["text"], add_special_tokens=True)["input_ids"]
            self.assertEqual(chunk["token_count"], len(actual))
            self.assertLessEqual(chunk["token_count"], 512)

    def test_multiple_speakers_are_preserved(self):
        chunks = chunk_segments(
            [
                {"speaker": "讲者A", "text": "甲" * 300},
                {"speaker": "讲者B", "text": "乙" * 300},
            ],
            "note-2",
            "user-2",
            tokenizer=self.tokenizer,
            chunk_size_tokens=448,
            overlap_tokens=64,
        )

        speakers = {speaker for chunk in chunks for speaker in chunk["speaker"].split(",")}
        self.assertEqual(speakers, {"讲者A", "讲者B"})

    def test_invalid_overlap_is_rejected(self):
        with self.assertRaises(ValueError):
            chunk_segments(
                [{"speaker": "A", "text": "测试"}],
                "note-3",
                "user-3",
                tokenizer=self.tokenizer,
                chunk_size_tokens=64,
                overlap_tokens=64,
            )

    def test_effective_limit_never_exceeds_tokenizer_native_limit(self):
        tokenizer = SimpleNamespace(model_max_length=256)
        self.assertEqual(get_effective_max_seq_length(tokenizer), 256)


if __name__ == "__main__":
    unittest.main()
