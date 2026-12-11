"""SQLite transactional storage for Smart Internship Practice Queue."""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

ROOT = Path(__file__).resolve().parent
IS_VERCEL = bool(os.environ.get("VERCEL"))
DEFAULT_DB_PATH = Path("/tmp/practice.db") if IS_VERCEL else (ROOT / "data" / "practice.db")


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    path = db_path or DEFAULT_DB_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA foreign_keys=ON;")
    return conn


@contextmanager
def write_tx(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Short atomic write transaction using BEGIN IMMEDIATE."""
    conn.execute("BEGIN IMMEDIATE;")
    try:
        yield conn
        conn.execute("COMMIT;")
    except Exception:
        conn.execute("ROLLBACK;")
        raise


def init_db(db_path: Path | None = None) -> None:
    conn = get_connection(db_path)
    try:
        conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS problems (
                    id TEXT PRIMARY KEY,
                    platform TEXT NOT NULL,
                    contest_id TEXT NOT NULL,
                    contest_name TEXT NOT NULL,
                    contest_date_utc TEXT,
                    problem_index TEXT,
                    title TEXT NOT NULL,
                    url TEXT NOT NULL UNIQUE,
                    raw_rating INTEGER,
                    raw_difficulty TEXT,
                    difficulty_bucket TEXT NOT NULL DEFAULT 'Medium',
                    tags_json TEXT NOT NULL DEFAULT '[]',
                    description_snippet TEXT NOT NULL DEFAULT '',
                    discovered_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS recommendation_scores (
                    problem_id TEXT PRIMARY KEY REFERENCES problems(id) ON DELETE CASCADE,
                    algo_version TEXT NOT NULL,
                    total_score REAL NOT NULL,
                    oa_relevance REAL NOT NULL,
                    dsa_value REAL NOT NULL,
                    difficulty_score REAL NOT NULL,
                    topic_coverage REAL NOT NULL,
                    recency_score REAL NOT NULL,
                    explanation_json TEXT NOT NULL,
                    scored_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS user_progress (
                    problem_id TEXT PRIMARY KEY REFERENCES problems(id) ON DELETE CASCADE,
                    status TEXT NOT NULL DEFAULT 'not_started'
                        CHECK(status IN ('not_started', 'in_progress', 'solved', 'skipped')),
                    date_added_utc TEXT NOT NULL,
                    date_attempted_utc TEXT,
                    date_solved_utc TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    notes TEXT NOT NULL DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS queue_slots (
                    problem_id TEXT PRIMARY KEY REFERENCES problems(id) ON DELETE CASCADE,
                    state TEXT NOT NULL CHECK(state IN ('active', 'waitlist')),
                    rank_order INTEGER NOT NULL DEFAULT 999,
                    tier TEXT NOT NULL DEFAULT 'waitlist'
                        CHECK(tier IN ('must_do', 'recommended', 'stretch', 'waitlist')),
                    updated_at_utc TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS sync_history (
                    platform TEXT PRIMARY KEY,
                    last_attempt_utc TEXT,
                    last_success_utc TEXT,
                    ok INTEGER NOT NULL DEFAULT 0,
                    contests_checked INTEGER NOT NULL DEFAULT 0,
                    problems_discovered INTEGER NOT NULL DEFAULT 0,
                    rejected_count INTEGER NOT NULL DEFAULT 0,
                    error TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_problems_platform ON problems(platform);
                CREATE INDEX IF NOT EXISTS idx_queue_state_rank ON queue_slots(state, rank_order);
                CREATE INDEX IF NOT EXISTS idx_progress_status ON user_progress(status);
                """
            )
        # Safe additive migrations for existing DBs (preserves all user_progress & history)
        existing_prob_cols = {r["name"] for r in conn.execute("PRAGMA table_info(problems)").fetchall()}
        if "problem_index" not in existing_prob_cols:
            conn.execute("ALTER TABLE problems ADD COLUMN problem_index TEXT;")
        if "description_snippet" not in existing_prob_cols:
            conn.execute("ALTER TABLE problems ADD COLUMN description_snippet TEXT NOT NULL DEFAULT '';")

        existing_sync_cols = {r["name"] for r in conn.execute("PRAGMA table_info(sync_history)").fetchall()}
        if "rejected_count" not in existing_sync_cols:
            conn.execute("ALTER TABLE sync_history ADD COLUMN rejected_count INTEGER NOT NULL DEFAULT 0;")
    finally:
        conn.close()
