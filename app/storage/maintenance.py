# -*- coding: utf-8 -*-
"""Cross-process guards for safe live-store maintenance."""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from filelock import FileLock, Timeout

from app.config import DB_PATH


LOCK_DIR = Path(DB_PATH).parent / "runtime_locks"
MAINTENANCE_LOCK_PATH = LOCK_DIR / "rebuild.lock"
_service_lock: FileLock | None = None


def _lock_dir() -> Path:
    LOCK_DIR.mkdir(parents=True, exist_ok=True)
    return LOCK_DIR


def acquire_service_runtime_lock() -> None:
    """Register this API process and refuse startup during a rebuild."""
    global _service_lock
    if _service_lock is not None:
        return
    lock_dir = _lock_dir()
    gate = FileLock(str(MAINTENANCE_LOCK_PATH))
    try:
        gate.acquire(timeout=0)
    except Timeout as exc:
        raise RuntimeError(
            "MeetAgent retrieval stores are under maintenance; retry service startup later"
        ) from exc
    try:
        service_lock = FileLock(str(lock_dir / f"service-{os.getpid()}.lock"))
        service_lock.acquire(timeout=0)
        _service_lock = service_lock
    finally:
        gate.release()


def release_service_runtime_lock() -> None:
    global _service_lock
    service_lock = _service_lock
    _service_lock = None
    if service_lock is None:
        return
    lock_path = Path(service_lock.lock_file)
    service_lock.release(force=True)
    try:
        lock_path.unlink()
    except FileNotFoundError:
        pass


@contextmanager
def rebuild_maintenance_window() -> Iterator[None]:
    """Block service startup and reject rebuilds while any API process is live."""
    lock_dir = _lock_dir()
    gate = FileLock(str(MAINTENANCE_LOCK_PATH))
    try:
        gate.acquire(timeout=0)
    except Timeout as exc:
        raise RuntimeError("another rebuild or service startup is already in progress") from exc

    active_service_locks: list[str] = []
    try:
        for lock_path in sorted(lock_dir.glob("service-*.lock")):
            probe = FileLock(str(lock_path))
            try:
                probe.acquire(timeout=0)
            except Timeout:
                active_service_locks.append(str(lock_path))
                continue
            try:
                probe.release(force=True)
                lock_path.unlink(missing_ok=True)
            finally:
                if probe.is_locked:
                    probe.release(force=True)
        if active_service_locks:
            raise RuntimeError(
                "MeetAgent API service is still running. Stop every backend process "
                f"before rebuilding; active locks={active_service_locks}"
            )
        yield
    finally:
        gate.release(force=True)
