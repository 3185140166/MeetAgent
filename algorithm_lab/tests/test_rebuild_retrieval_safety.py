# -*- coding: utf-8 -*-
from __future__ import annotations

import argparse
import unittest

from app.storage.maintenance import (
    acquire_service_runtime_lock,
    rebuild_maintenance_window,
    release_service_runtime_lock,
)
from scripts.rebuild_retrieval_stores import (
    PROJECT_ROOT,
    _positive_int,
    _validate_path_layout,
    _worker_build_chroma,
    _worker_inventory_chroma,
)


class RebuildRetrievalSafetyTests(unittest.TestCase):
    def test_positive_batch_size_parser(self):
        self.assertEqual(_positive_int("128"), 128)
        for value in ("0", "-1"):
            with self.assertRaises(argparse.ArgumentTypeError):
                _positive_int(value)

    def test_accepts_default_sibling_layout(self):
        _validate_path_layout(
            db_path=PROJECT_ROOT / "data" / "meetagent.db",
            chroma_path=PROJECT_ROOT / "data" / "chroma",
            backup_dir=PROJECT_ROOT / "data" / "backups" / "future-run",
        )

    def test_rejects_database_inside_chroma(self):
        with self.assertRaisesRegex(ValueError, "must not contain"):
            _validate_path_layout(
                db_path=PROJECT_ROOT / "data" / "chroma" / "meetagent.db",
                chroma_path=PROJECT_ROOT / "data" / "chroma",
            )

    def test_rejects_backup_that_contains_live_paths(self):
        with self.assertRaisesRegex(ValueError, "must not contain a live"):
            _validate_path_layout(
                db_path=PROJECT_ROOT / "data" / "meetagent.db",
                chroma_path=PROJECT_ROOT / "data" / "chroma",
                backup_dir=PROJECT_ROOT / "data",
            )

    def test_hidden_worker_refuses_live_stores(self):
        args = argparse.Namespace(
            batch_size=1,
            worker_db=str(PROJECT_ROOT / "data" / "meetagent.db"),
            worker_chroma_path=str(PROJECT_ROOT / "data" / "chroma"),
            worker_output=str(PROJECT_ROOT / "data" / "worker-output.json"),
        )
        with self.assertRaisesRegex(ValueError, "refuses to use the live SQLite"):
            _worker_build_chroma(args)

    def test_rebuild_refuses_active_api_service(self):
        acquire_service_runtime_lock()
        try:
            with self.assertRaisesRegex(RuntimeError, "API service is still running"):
                with rebuild_maintenance_window():
                    self.fail("maintenance window must not open while service lock is held")
        finally:
            release_service_runtime_lock()

    def test_hidden_inventory_worker_rejects_arbitrary_output(self):
        args = argparse.Namespace(
            worker_chroma_path=str(PROJECT_ROOT / "data" / "chroma"),
            worker_output=str(PROJECT_ROOT / "README.md"),
            collection="meet_chunks",
        )
        with self.assertRaisesRegex(ValueError, "chroma_inventory_"):
            _worker_inventory_chroma(args)


if __name__ == "__main__":
    unittest.main()
