# -*- coding: utf-8 -*-
from __future__ import annotations

import sqlite3
import unittest

from app.agent.eval_samples import decode_eval_sample
from app.storage.db import ensure_schema_migrations


class AgentEvalTraceTests(unittest.TestCase):
    def test_additive_migration_adds_execution_trace(self):
        conn = sqlite3.connect(":memory:")
        try:
            conn.execute("CREATE TABLE chunks (chunk_id TEXT PRIMARY KEY)")
            conn.execute(
                "CREATE TABLE agent_eval_samples (sample_id TEXT PRIMARY KEY)"
            )

            ensure_schema_migrations(conn)

            chunk_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(chunks)")
            }
            eval_columns = {
                row[1]
                for row in conn.execute("PRAGMA table_info(agent_eval_samples)")
            }
            self.assertTrue(
                {"token_count", "char_start", "char_end", "chunking_version"}
                <= chunk_columns
            )
            self.assertIn("execution_trace", eval_columns)
        finally:
            conn.close()

    def test_decode_eval_sample_parses_execution_trace(self):
        decoded = decode_eval_sample(
            {
                "tool_trace": "[]",
                "tool_results": "[]",
                "sources": "[]",
                "verification": "{}",
                "execution_trace": '{"mode":"stride_lite","retrieval_count":2}',
            }
        )

        self.assertEqual(decoded["execution_trace"]["mode"], "stride_lite")
        self.assertEqual(decoded["execution_trace"]["retrieval_count"], 2)


if __name__ == "__main__":
    unittest.main()
