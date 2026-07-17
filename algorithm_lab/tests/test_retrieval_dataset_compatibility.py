# -*- coding: utf-8 -*-
from __future__ import annotations

import sqlite3
import unittest

from algorithm_lab.runners.run_retrieval_eval import (
    compute_corpus_chunk_text_sha256,
    validate_chunk_labels,
)


class RetrievalDatasetCompatibilityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute(
            """
            CREATE TABLE chunks (
                chunk_id TEXT PRIMARY KEY,
                note_id TEXT,
                user_id TEXT,
                chunk_index INTEGER,
                text TEXT,
                token_count INTEGER,
                char_start INTEGER,
                char_end INTEGER,
                chunking_version TEXT
            )
            """
        )
        self.conn.execute(
            "INSERT INTO chunks VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("note:v2:00000", "note", "user", 0, "证据", 4, 0, 2, "v2"),
        )
        self.fingerprint = compute_corpus_chunk_text_sha256(self.conn)

    def tearDown(self) -> None:
        self.conn.close()

    def test_accepts_labels_present_in_current_corpus(self):
        result = validate_chunk_labels(
            [{
                "relevant_chunk_ids": ["note:v2:00000"],
                "corpus_chunk_text_sha256": self.fingerprint,
            }],
            conn=self.conn,
        )
        self.assertEqual(result["coverage"], 1.0)
        self.assertEqual(result["corpus_chunking_versions"], ["v2"])
        self.assertEqual(result["corpus_chunk_text_sha256"], self.fingerprint)

    def test_rejects_stale_chunk_labels(self):
        with self.assertRaisesRegex(ValueError, "incompatible"):
            validate_chunk_labels(
                [{"relevant_chunk_ids": ["note:00000"]}],
                conn=self.conn,
            )

    def test_allows_dataset_without_chunk_strict_labels(self):
        result = validate_chunk_labels(
            [{"relevant_note_ids": ["note"]}],
            conn=self.conn,
        )
        self.assertIsNone(result["coverage"])

    def test_rejects_scalar_label_field(self):
        with self.assertRaisesRegex(ValueError, "must be a JSON array"):
            validate_chunk_labels(
                [{"relevant_chunk_ids": "note:v2:00000"}],
                conn=self.conn,
            )

    def test_rejects_blank_label_in_nonempty_list(self):
        with self.assertRaisesRegex(ValueError, "must be a non-empty string"):
            validate_chunk_labels(
                [{"relevant_chunk_ids": [""]}],
                conn=self.conn,
            )

    def test_rejects_label_with_surrounding_whitespace(self):
        with self.assertRaisesRegex(ValueError, "surrounding whitespace"):
            validate_chunk_labels(
                [{"relevant_chunk_ids": [" note:v2:00000"]}],
                conn=self.conn,
            )

    def test_requires_corpus_fingerprint_for_present_labels(self):
        with self.assertRaisesRegex(ValueError, "must declare"):
            validate_chunk_labels(
                [{"relevant_chunk_ids": ["note:v2:00000"]}],
                conn=self.conn,
            )

    def test_rejects_chunk_text_drift_with_same_id(self):
        self.conn.execute(
            "UPDATE chunks SET text = ?, token_count = ?, char_end = ? WHERE chunk_id = ?",
            ("变化后的证据", 8, 6, "note:v2:00000"),
        )
        with self.assertRaisesRegex(ValueError, "fingerprint mismatch"):
            validate_chunk_labels(
                [{
                    "relevant_chunk_ids": ["note:v2:00000"],
                    "corpus_chunk_text_sha256": self.fingerprint,
                }],
                conn=self.conn,
            )


if __name__ == "__main__":
    unittest.main()
