# -*- coding: utf-8 -*-
import sqlite3
import os
from app.config import DB_PATH


_CHUNK_MIGRATIONS = {
    "token_count": "INTEGER",
    "char_start": "INTEGER",
    "char_end": "INTEGER",
    "chunking_version": "TEXT",
}

_AGENT_EVAL_SAMPLE_MIGRATIONS = {
    "execution_trace": "TEXT",
}


def _ensure_columns(
    conn: sqlite3.Connection,
    table: str,
    migrations: dict[str, str],
) -> None:
    exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table,),
    ).fetchone()
    if not exists:
        return
    columns = {
        row[1]
        for row in conn.execute(f"PRAGMA table_info({table})").fetchall()
    }
    for column, sql_type in migrations.items():
        if column not in columns:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}")


def ensure_schema_migrations(conn: sqlite3.Connection) -> None:
    """Apply small additive migrations that CREATE TABLE IF NOT EXISTS cannot cover."""
    _ensure_columns(conn, "chunks", _CHUNK_MIGRATIONS)
    _ensure_columns(conn, "agent_eval_samples", _AGENT_EVAL_SAMPLE_MIGRATIONS)


def get_connection() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db() -> None:
    schema_path = os.path.join(os.path.dirname(__file__), "schema.sql")
    with open(schema_path, "r", encoding="utf-8") as f:
        schema = f.read()
    with get_connection() as conn:
        conn.executescript(schema)
        ensure_schema_migrations(conn)
    print(f"Database initialized at {DB_PATH}")


if __name__ == "__main__":
    init_db()
