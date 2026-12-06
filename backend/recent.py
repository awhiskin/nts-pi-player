"""Recently played archive episodes, kept in a small SQLite file.

One row per episode (keyed by its article path); replaying an episode
just moves its listened_at forward. Anything older than a week is
pruned on every read and write, so there's no background cleanup job.

Each call opens its own short-lived connection: callers run these via
asyncio.to_thread, and sqlite3 connections don't like crossing threads.
"""

import json
import sqlite3
import time
from pathlib import Path
from typing import Optional

from backend import state

DB_PATH = state.STATE_DIR / "recent.db"
RETENTION_SECONDS = 7 * 24 * 3600

_SCHEMA = """
CREATE TABLE IF NOT EXISTS listens (
    path        TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    artwork     TEXT,
    location    TEXT NOT NULL,
    genre_ids   TEXT NOT NULL,
    listened_at REAL NOT NULL
)
"""


def _connect(db_path: Optional[Path]) -> sqlite3.Connection:
    # Read DB_PATH at call time (not as a default arg) so tests can patch it.
    path = Path(db_path) if db_path is not None else DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(_SCHEMA)
    return conn


def _prune(conn: sqlite3.Connection, now: float) -> None:
    conn.execute("DELETE FROM listens WHERE listened_at < ?", (now - RETENTION_SECONDS,))


def record(
    path: str,
    title: str,
    artwork: Optional[str],
    location: str,
    genre_ids: list[str],
    *,
    now: Optional[float] = None,
    db_path: Optional[Path] = None,
) -> None:
    now = time.time() if now is None else now
    conn = _connect(db_path)
    try:
        with conn:
            conn.execute(
                """
                INSERT INTO listens (path, title, artwork, location, genre_ids, listened_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(path) DO UPDATE SET
                    -- A replay recorded with less information (e.g. after a
                    -- backend restart, or an offline episode fetch) mustn't
                    -- wipe what an earlier listen already stored.
                    title = COALESCE(NULLIF(excluded.title, ''), title),
                    artwork = COALESCE(NULLIF(excluded.artwork, ''), artwork),
                    location = COALESCE(NULLIF(excluded.location, ''), location),
                    genre_ids = CASE WHEN excluded.genre_ids = '[]'
                                     THEN genre_ids ELSE excluded.genre_ids END,
                    listened_at = excluded.listened_at
                """,
                (path, title or "", artwork, location or "", json.dumps(list(genre_ids)), now),
            )
            _prune(conn, now)
    finally:
        conn.close()


def listens(*, now: Optional[float] = None, db_path: Optional[Path] = None) -> list[dict]:
    """All listens within the retention window, newest first."""
    now = time.time() if now is None else now
    conn = _connect(db_path)
    try:
        with conn:
            _prune(conn, now)
        rows = conn.execute(
            "SELECT path, title, artwork, location, genre_ids, listened_at"
            " FROM listens ORDER BY listened_at DESC"
        ).fetchall()
    finally:
        conn.close()
    out = []
    for path, title, artwork, location, genre_ids, listened_at in rows:
        try:
            ids = json.loads(genre_ids)
        except (TypeError, ValueError):
            ids = []
        out.append({
            "path": path,
            "title": title,
            "artwork": artwork,
            "location": location,
            "genre_ids": ids if isinstance(ids, list) else [],
            "listened_at": float(listened_at),
        })
    return out
