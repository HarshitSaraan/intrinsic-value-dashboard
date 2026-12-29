from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from backend.utils.paths import FINANCIALS_DB_PATH, get_writable_path


def get_db_path() -> Path:
    return get_writable_path(FINANCIALS_DB_PATH)


def init_db() -> None:
    """Ensure the financials_cache SQLite table exists."""
    db_path = get_db_path()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_path, timeout=10) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS financials_cache (
                symbol TEXT PRIMARY KEY,
                data TEXT NOT NULL,
                updated_at REAL NOT NULL
            )
            """
        )
        conn.commit()


def get_cached_financials(symbol: str) -> tuple[dict[str, Any], float] | None:
    """Return (data_dict, updated_at) for symbol, or None if not cached."""
    init_db()
    with sqlite3.connect(get_db_path(), timeout=10) as conn:
        row = conn.execute(
            "SELECT data, updated_at FROM financials_cache WHERE symbol = ?",
            (symbol.upper(),),
        ).fetchone()
    if not row:
        return None
    try:
        return json.loads(row[0]), float(row[1])
    except (ValueError, TypeError):
        return None


def save_cached_financials(symbol: str, data: dict[str, Any]) -> None:
    """Insert or update cached financials JSON for a symbol."""
    init_db()
    payload = json.dumps(data)
    now = time.time()
    with sqlite3.connect(get_db_path(), timeout=10) as conn:
        conn.execute(
            """
            INSERT INTO financials_cache (symbol, data, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(symbol) DO UPDATE SET
                data = excluded.data,
                updated_at = excluded.updated_at
            """,
            (symbol.upper(), payload, now),
        )
        conn.commit()
