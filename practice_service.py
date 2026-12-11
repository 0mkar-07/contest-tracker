"""Core service for Smart Internship Practice Queue: collection, scoring, replacement, and atomic replenishment."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from fetchers import DEFAULT_HEADERS, to_iso_utc
from practice_adapters import (
    fetch_atcoder_problems,
    fetch_codechef_problems,
    fetch_codeforces_problems,
    fetch_leetcode_problems,
)
from practice_db import get_connection, init_db, write_tx
from practice_scorer import extract_canonical_topics, score_problem

logger = logging.getLogger("practice.service")

MAX_ACTIVE = 20
REPLACEMENT_THRESHOLD = 3.0
MIN_QUALITY_SCORE = 35.0
TARGET_MIX = {"Easy": 4, "Medium": 12, "Hard": 4}

_REFRESH_LOCK = asyncio.Lock()


def _tier_for_rank(rank: int) -> str:
    if rank <= 5:
        return "must_do"
    if rank <= 15:
        return "recommended"
    return "stretch"


def _compute_active_topic_counts(conn) -> dict[str, int]:
    rows = conn.execute(
        """
        SELECT p.tags_json FROM queue_slots q
        JOIN problems p ON p.id = q.problem_id
        WHERE q.state = 'active'
        """
    ).fetchall()
    counts: dict[str, int] = {}
    for r in rows:
        for t in extract_canonical_topics(json.loads(r["tags_json"] or "[]")):
            counts[t] = counts.get(t, 0) + 1
    return counts


def _difficulty_bonus(bucket: str, active_diff_counts: dict[str, int]) -> float:
    """Small tie-breaker bonus to steer toward 20% Easy / 60% Medium / 20% Hard."""
    target = TARGET_MIX.get(bucket)
    if target is None:
        return 0.0
    deficit = target - active_diff_counts.get(bucket, 0)
    return max(-1.5, min(2.5, deficit * 0.5))


def _rebalance_and_rerank(conn, now_iso: str) -> None:
    """Inside an open write_tx: fill open active slots, apply +3 replacement when full, and assign tiers."""
    # Remove any solved/skipped items from queue_slots
    conn.execute(
        """
        DELETE FROM queue_slots
        WHERE problem_id IN (
            SELECT problem_id FROM user_progress WHERE status IN ('solved', 'skipped')
        )
        """
    )

    # Fetch current active items with scores & status
    active_rows = conn.execute(
        """
        SELECT q.problem_id, p.difficulty_bucket, p.tags_json,
               r.total_score, u.status
        FROM queue_slots q
        JOIN problems p ON p.id = q.problem_id
        JOIN recommendation_scores r ON r.problem_id = q.problem_id
        JOIN user_progress u ON u.problem_id = q.problem_id
        WHERE q.state = 'active'
        ORDER BY r.total_score DESC
        """
    ).fetchall()

    active_ids = {r["problem_id"] for r in active_rows}
    diff_counts: dict[str, int] = {}
    for r in active_rows:
        b = r["difficulty_bucket"]
        diff_counts[b] = diff_counts.get(b, 0) + 1

    # Eligible waitlist / unqueued candidates (not_started only, quality >= MIN_QUALITY_SCORE)
    cand_rows = conn.execute(
        """
        SELECT p.id, p.difficulty_bucket, r.total_score
        FROM problems p
        JOIN recommendation_scores r ON r.problem_id = p.id
        JOIN user_progress u ON u.problem_id = p.id
        WHERE u.status = 'not_started'
          AND r.total_score >= ?
          AND p.id NOT IN (SELECT problem_id FROM queue_slots WHERE state = 'active')
        ORDER BY r.total_score DESC
        """,
        (MIN_QUALITY_SCORE,),
    ).fetchall()

    candidates = [dict(c) for c in cand_rows]

    # 1. Fill empty slots up to MAX_ACTIVE (no +3 threshold required when slots are open)
    while len(active_rows) < MAX_ACTIVE and candidates:
        candidates.sort(
            key=lambda c: c["total_score"] + _difficulty_bonus(c["difficulty_bucket"], diff_counts),
            reverse=True,
        )
        chosen = candidates.pop(0)
        conn.execute(
            """
            INSERT INTO queue_slots (problem_id, state, rank_order, tier, updated_at_utc)
            VALUES (?, 'active', 999, 'stretch', ?)
            ON CONFLICT(problem_id) DO UPDATE SET state='active', updated_at_utc=excluded.updated_at_utc
            """,
            (chosen["id"], now_iso),
        )
        b = chosen["difficulty_bucket"]
        diff_counts[b] = diff_counts.get(b, 0) + 1
        active_ids.add(chosen["id"])
        active_rows.append({"problem_id": chosen["id"], "total_score": chosen["total_score"], "status": "not_started", "difficulty_bucket": b})

    # 2. When queue is full (20/20), replace lowest not_started item ONLY if candidate beats it by >= +3.0
    if len(active_rows) >= MAX_ACTIVE and candidates:
        evictable = sorted(
            [dict(r) for r in active_rows if r["status"] == "not_started"],
            key=lambda x: x["total_score"],
        )
        for cand in candidates:
            if not evictable:
                break
            lowest = evictable[0]
            if cand["total_score"] >= lowest["total_score"] + REPLACEMENT_THRESHOLD:
                # Demote lowest to waitlist, promote cand to active
                conn.execute(
                    "UPDATE queue_slots SET state='waitlist', tier='waitlist', rank_order=999, updated_at_utc=? WHERE problem_id=?",
                    (now_iso, lowest["problem_id"]),
                )
                conn.execute(
                    """
                    INSERT INTO queue_slots (problem_id, state, rank_order, tier, updated_at_utc)
                    VALUES (?, 'active', 999, 'stretch', ?)
                    ON CONFLICT(problem_id) DO UPDATE SET state='active', updated_at_utc=excluded.updated_at_utc
                    """,
                    (cand["id"], now_iso),
                )
                evictable.pop(0)
            else:
                break

    # 3. Ensure remaining not_started problems are recorded in waitlist
    conn.execute(
        """
        INSERT OR IGNORE INTO queue_slots (problem_id, state, rank_order, tier, updated_at_utc)
        SELECT p.id, 'waitlist', 999, 'waitlist', ?
        FROM problems p
        JOIN user_progress u ON u.problem_id = p.id
        WHERE u.status = 'not_started'
          AND p.id NOT IN (SELECT problem_id FROM queue_slots)
        """,
        (now_iso,),
    )

    # 4. Recompute ranks & tiers for active queue (capped strictly at MAX_ACTIVE)
    final_active = conn.execute(
        """
        SELECT q.problem_id, r.total_score
        FROM queue_slots q
        JOIN recommendation_scores r ON r.problem_id = q.problem_id
        WHERE q.state = 'active'
        ORDER BY r.total_score DESC
        """
    ).fetchall()

    for idx, row in enumerate(final_active, start=1):
        if idx <= MAX_ACTIVE:
            conn.execute(
                "UPDATE queue_slots SET rank_order=?, tier=?, updated_at_utc=? WHERE problem_id=?",
                (idx, _tier_for_rank(idx), now_iso, row["problem_id"]),
            )
        else:
            conn.execute(
                "UPDATE queue_slots SET state='waitlist', rank_order=999, tier='waitlist', updated_at_utc=? WHERE problem_id=?",
                (now_iso, row["problem_id"]),
            )


def ingest_candidates_and_rebalance(
    candidates: list[dict[str, Any]],
    sync_results: dict[str, tuple[int, int, str | None]] | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Pure DB transactional step (no network calls inside write_tx)."""
    init_db(db_path)
    now = datetime.now(timezone.utc)
    now_iso = to_iso_utc(now)
    new_discovered = 0
    records_corrected = 0

    conn = get_connection(db_path)
    try:
        with write_tx(conn):
            active_topics = _compute_active_topic_counts(conn)

            # Deduplicate incoming candidates by stable id & url
            seen_ids: set[str] = set()
            seen_urls: set[str] = set()
            for p in candidates:
                pid = p["id"]
                purl = p["url"]
                if pid in seen_ids or purl in seen_urls:
                    continue
                seen_ids.add(pid)
                seen_urls.add(purl)

                existing = conn.execute(
                    "SELECT id, contest_id, contest_name, problem_index FROM problems WHERE id = ? OR url = ?",
                    (pid, purl),
                ).fetchone()

                p_idx = p.get("problem_index") or ""
                p_desc = p.get("description_snippet") or ""

                if existing:
                    target_id = existing["id"]
                    if (
                        existing["contest_id"] != p["contest_id"]
                        or existing["contest_name"] != p["contest_name"]
                        or (existing["problem_index"] or "") != p_idx
                    ):
                        records_corrected += 1
                    conn.execute(
                        """
                        UPDATE problems
                        SET contest_id=?, contest_name=?,
                            contest_date_utc=CASE WHEN ? != '' THEN ? ELSE contest_date_utc END,
                            problem_index=CASE WHEN ? != '' THEN ? ELSE problem_index END,
                            title=?,
                            raw_rating=COALESCE(?, raw_rating),
                            raw_difficulty=COALESCE(?, raw_difficulty),
                            difficulty_bucket=CASE WHEN ? != 'Unknown' THEN ? ELSE difficulty_bucket END,
                            tags_json=CASE WHEN ? != '[]' THEN ? ELSE tags_json END,
                            description_snippet=CASE WHEN ? != '' THEN ? ELSE description_snippet END
                        WHERE id=?
                        """,
                        (
                            p["contest_id"], p["contest_name"],
                            p["contest_date_utc"], p["contest_date_utc"],
                            p_idx, p_idx,
                            p["title"],
                            p["raw_rating"], p["raw_difficulty"],
                            p["difficulty_bucket"], p["difficulty_bucket"],
                            json.dumps(p["tags"]), json.dumps(p["tags"]),
                            p_desc, p_desc,
                            target_id,
                        ),
                    )
                else:
                    target_id = pid
                    new_discovered += 1
                    conn.execute(
                        """
                        INSERT INTO problems (
                            id, platform, contest_id, contest_name, contest_date_utc, problem_index,
                            title, url, raw_rating, raw_difficulty, difficulty_bucket,
                            tags_json, description_snippet, discovered_at_utc
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            pid, p["platform"], p["contest_id"], p["contest_name"], p["contest_date_utc"], p_idx,
                            p["title"], purl, p["raw_rating"], p["raw_difficulty"], p["difficulty_bucket"],
                            json.dumps(p["tags"]), p_desc, now_iso,
                        ),
                    )
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO user_progress (problem_id, status, date_added_utc)
                        VALUES (?, 'not_started', ?)
                        """,
                        (pid, now_iso),
                    )

                scored = score_problem(p, active_topic_counts=active_topics, now=now)
                conn.execute(
                    """
                    INSERT INTO recommendation_scores (
                        problem_id, algo_version, total_score, oa_relevance, dsa_value,
                        difficulty_score, topic_coverage, recency_score, explanation_json, scored_at_utc
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(problem_id) DO UPDATE SET
                        algo_version=excluded.algo_version,
                        total_score=excluded.total_score,
                        oa_relevance=excluded.oa_relevance,
                        dsa_value=excluded.dsa_value,
                        difficulty_score=excluded.difficulty_score,
                        topic_coverage=excluded.topic_coverage,
                        recency_score=excluded.recency_score,
                        explanation_json=excluded.explanation_json,
                        scored_at_utc=excluded.scored_at_utc
                    """,
                    (
                        target_id,
                        scored["algo_version"],
                        scored["total_score"],
                        scored["oa_relevance"],
                        scored["dsa_value"],
                        scored["difficulty_score"],
                        scored["topic_coverage"],
                        scored["recency_score"],
                        json.dumps(scored["explanation"]),
                        now_iso,
                    ),
                )

            if sync_results:
                for plat, (c_count, rej_count, err) in sync_results.items():
                    ok = 1 if err is None else 0
                    conn.execute(
                        """
                        INSERT INTO sync_history (
                            platform, last_attempt_utc, last_success_utc, ok, contests_checked, problems_discovered, rejected_count, error
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(platform) DO UPDATE SET
                            last_attempt_utc=excluded.last_attempt_utc,
                            last_success_utc=CASE WHEN excluded.ok=1 THEN excluded.last_success_utc ELSE sync_history.last_success_utc END,
                            ok=excluded.ok,
                            contests_checked=excluded.contests_checked,
                            problems_discovered=excluded.problems_discovered,
                            rejected_count=excluded.rejected_count,
                            error=excluded.error
                        """,
                        (plat, now_iso, now_iso if ok else None, ok, c_count, len([x for x in candidates if x["platform"] == plat]), rej_count, err),
                    )

            _rebalance_and_rerank(conn, now_iso)
    finally:
        conn.close()

    return {"new_discovered": new_discovered, "records_corrected": records_corrected, "synced_at_utc": now_iso}


async def refresh_practice_queue(
    contest_limit: int = 10,
    contest_offset: int = 0,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Fetch problems from all 4 platforms in parallel (outside DB tx), then score & rebalance atomically."""
    async with _REFRESH_LOCK:
        async with httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=20.0, follow_redirects=True) as client:
            cf_res, ac_res, lc_res, cc_res = await asyncio.gather(
                fetch_codeforces_problems(client, contest_limit, contest_offset),
                fetch_atcoder_problems(client, contest_limit, contest_offset),
                fetch_leetcode_problems(client, contest_limit, contest_offset),
                fetch_codechef_problems(client, contest_limit, contest_offset),
            )

        all_candidates = cf_res[0] + ac_res[0] + lc_res[0] + cc_res[0]
        sync_results = {
            "Codeforces": (cf_res[1], cf_res[2], cf_res[3]),
            "AtCoder": (ac_res[1], ac_res[2], ac_res[3]),
            "LeetCode": (lc_res[1], lc_res[2], lc_res[3]),
            "CodeChef": (cc_res[1], cc_res[2], cc_res[3]),
        }
        res = ingest_candidates_and_rebalance(all_candidates, sync_results=sync_results, db_path=db_path)
        payload = get_practice_dashboard(db_path=db_path)
        payload["new_discovered"] = res["new_discovered"]
        payload["records_corrected"] = res["records_corrected"]
        return payload


def update_problem_status_tx(
    problem_id: str,
    status: str | None = None,
    notes: str | None = None,
    db_path: Path | None = None,
) -> dict[str, Any]:
    """Atomically update problem status/notes and immediately replenish active queue if solved/skipped."""
    init_db(db_path)
    now_iso = to_iso_utc(datetime.now(timezone.utc))
    conn = get_connection(db_path)
    try:
        with write_tx(conn):
            row = conn.execute("SELECT * FROM user_progress WHERE problem_id = ?", (problem_id,)).fetchone()
            if not row:
                raise KeyError(f"Problem not found: {problem_id}")

            new_status = status or row["status"]
            new_notes = notes if notes is not None else row["notes"]
            date_attempted = row["date_attempted_utc"]
            date_solved = row["date_solved_utc"]
            attempts = row["attempt_count"]

            if status == "in_progress" and row["status"] != "in_progress":
                date_attempted = date_attempted or now_iso
                attempts += 1
            elif status == "solved":
                date_attempted = date_attempted or now_iso
                date_solved = now_iso
                if row["status"] == "not_started":
                    attempts += 1
            elif status == "not_started":
                date_solved = None

            conn.execute(
                """
                UPDATE user_progress
                SET status=?, date_attempted_utc=?, date_solved_utc=?, attempt_count=?, notes=?
                WHERE problem_id=?
                """,
                (new_status, date_attempted, date_solved, attempts, new_notes, problem_id),
            )

            # Immediate replenishment when solved or skipped
            if new_status in ("solved", "skipped"):
                _rebalance_and_rerank(conn, now_iso)
    finally:
        conn.close()

    return get_practice_dashboard(db_path=db_path)


def get_practice_dashboard(db_path: Path | None = None) -> dict[str, Any]:
    """Return active 20-question queue, solved/skipped history, sync statuses, and progress stats."""
    init_db(db_path)
    conn = get_connection(db_path)
    try:
        active_rows = conn.execute(
            """
            SELECT p.*, r.algo_version, r.total_score, r.oa_relevance, r.dsa_value,
                   r.difficulty_score, r.topic_coverage, r.recency_score, r.explanation_json,
                   u.status, u.date_added_utc, u.date_attempted_utc, u.date_solved_utc,
                   u.attempt_count, u.notes, q.rank_order, q.tier
            FROM queue_slots q
            JOIN problems p ON p.id = q.problem_id
            JOIN recommendation_scores r ON r.problem_id = p.id
            JOIN user_progress u ON u.problem_id = p.id
            WHERE q.state = 'active'
            ORDER BY q.rank_order ASC
            """
        ).fetchall()

        def _fmt(r) -> dict[str, Any]:
            tags = json.loads(r["tags_json"] or "[]")
            return {
                "id": r["id"],
                "platform": r["platform"],
                "contest_id": r["contest_id"],
                "contest_name": r["contest_name"],
                "contest_date_utc": r["contest_date_utc"],
                "problem_index": r["problem_index"] if "problem_index" in r.keys() else None,
                "title": r["title"],
                "url": r["url"],
                "raw_rating": r["raw_rating"],
                "raw_difficulty": r["raw_difficulty"],
                "difficulty": r["difficulty_bucket"],
                "tags": tags,
                "topics": extract_canonical_topics(tags),
                "score": r["total_score"],
                "score_breakdown": {
                    "algo_version": r["algo_version"],
                    "oa_relevance": r["oa_relevance"],
                    "dsa_value": r["dsa_value"],
                    "difficulty_score": r["difficulty_score"],
                    "topic_coverage": r["topic_coverage"],
                    "recency_score": r["recency_score"],
                },
                "explanation": json.loads(r["explanation_json"] or "[]"),
                "status": r["status"],
                "date_added_utc": r["date_added_utc"],
                "date_attempted_utc": r["date_attempted_utc"],
                "date_solved_utc": r["date_solved_utc"],
                "attempt_count": r["attempt_count"],
                "notes": r["notes"],
                "rank_order": r["rank_order"] if "rank_order" in r.keys() else None,
                "tier": r["tier"] if "tier" in r.keys() else None,
            }

        active = [_fmt(r) for r in active_rows]

        solved_rows = conn.execute(
            """
            SELECT p.*, r.algo_version, r.total_score, r.oa_relevance, r.dsa_value,
                   r.difficulty_score, r.topic_coverage, r.recency_score, r.explanation_json,
                   u.status, u.date_added_utc, u.date_attempted_utc, u.date_solved_utc,
                   u.attempt_count, u.notes
            FROM user_progress u
            JOIN problems p ON p.id = u.problem_id
            JOIN recommendation_scores r ON r.problem_id = p.id
            WHERE u.status = 'solved'
            ORDER BY u.date_solved_utc DESC
            """
        ).fetchall()

        skipped_rows = conn.execute(
            """
            SELECT p.*, r.algo_version, r.total_score, r.oa_relevance, r.dsa_value,
                   r.difficulty_score, r.topic_coverage, r.recency_score, r.explanation_json,
                   u.status, u.date_added_utc, u.date_attempted_utc, u.date_solved_utc,
                   u.attempt_count, u.notes
            FROM user_progress u
            JOIN problems p ON p.id = u.problem_id
            JOIN recommendation_scores r ON r.problem_id = p.id
            WHERE u.status = 'skipped'
            ORDER BY u.date_added_utc DESC
            """
        ).fetchall()

        waitlist_rows = conn.execute(
            """
            SELECT p.*, r.algo_version, r.total_score, r.oa_relevance, r.dsa_value,
                   r.difficulty_score, r.topic_coverage, r.recency_score, r.explanation_json,
                   u.status, u.date_added_utc, u.date_attempted_utc, u.date_solved_utc,
                   u.attempt_count, u.notes
            FROM queue_slots q
            JOIN problems p ON p.id = q.problem_id
            JOIN recommendation_scores r ON r.problem_id = p.id
            JOIN user_progress u ON u.problem_id = p.id
            WHERE q.state = 'waitlist'
            ORDER BY r.total_score DESC
            LIMIT 50
            """
        ).fetchall()

        waitlist_count = conn.execute(
            "SELECT COUNT(*) AS c FROM queue_slots WHERE state = 'waitlist'"
        ).fetchone()["c"]

        sync_rows = conn.execute("SELECT * FROM sync_history").fetchall()
        sync_status = {
            r["platform"]: {
                "ok": bool(r["ok"]),
                "last_attempt_utc": r["last_attempt_utc"],
                "last_success_utc": r["last_success_utc"],
                "contests_checked": r["contests_checked"],
                "problems_discovered": r["problems_discovered"],
                "rejected_count": r["rejected_count"] if "rejected_count" in r.keys() else 0,
                "error": r["error"],
            }
            for r in sync_rows
        }

        last_updated = max((r["last_success_utc"] or "" for r in sync_rows), default="") or None
        next_refresh = None
        if last_updated:
            try:
                dt = datetime.fromisoformat(last_updated.replace("Z", "+00:00")) + timedelta(hours=6)
                next_refresh = to_iso_utc(dt)
            except Exception:
                pass

        solved_count = len(solved_rows)
        in_progress_count = sum(1 for a in active if a["status"] == "in_progress")
        remaining_count = len(active)
        total_tracked = solved_count + remaining_count
        completion_pct = round((solved_count / total_tracked) * 100, 1) if total_tracked else 0.0

        return {
            "active_count": len(active),
            "max_active": MAX_ACTIVE,
            "waitlist_count": waitlist_count,
            "waitlist": [_fmt(r) for r in waitlist_rows],
            "active": active,
            "solved_history": [_fmt(r) for r in solved_rows],
            "skipped_history": [_fmt(r) for r in skipped_rows],
            "progress": {
                "solved": solved_count,
                "in_progress": in_progress_count,
                "remaining": remaining_count,
                "completion_pct": completion_pct,
            },
            "sync_status": sync_status,
            "last_updated_utc": last_updated,
            "next_refresh_utc": next_refresh,
        }
    finally:
        conn.close()
