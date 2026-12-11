"""Comprehensive verification suite for Smart Internship Practice Queue (all 10 required scenarios)."""

from __future__ import annotations

import asyncio
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from practice_db import get_connection, init_db, write_tx
from practice_service import (
    get_practice_dashboard,
    ingest_candidates_and_rebalance,
    refresh_practice_queue,
    update_problem_status_tx,
)


def _make_prob(
    idx: int,
    platform: str = "Codeforces",
    tags: list[str] | None = None,
    diff: str = "Medium",
    rating: int | None = 1400,
    days_ago: int = 2,
) -> dict:
    dt = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "id": f"{platform.lower()}:c1:{idx}",
        "platform": platform,
        "contest_id": f"{platform.lower()}:c1",
        "contest_name": f"{platform} Round {idx}",
        "contest_date_utc": dt,
        "title": f"Problem {idx}",
        "url": f"https://example.com/{platform.lower()}/{idx}",
        "raw_rating": rating,
        "raw_difficulty": diff if platform == "LeetCode" else None,
        "difficulty_bucket": diff,
        "tags": tags if tags is not None else ["binary search", "dp", "arrays"],
    }


def run_tests() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "test_practice.db"
        init_db(db)

        # Seed 25 candidates
        cands = [_make_prob(i) for i in range(1, 26)]
        ingest_candidates_and_rebalance(cands, db_path=db)
        dash = get_practice_dashboard(db_path=db)

        # 8. Queue never exceeds 20 active questions
        assert dash["active_count"] == 20, f"Expected 20, got {dash['active_count']}"
        assert dash["waitlist_count"] == 5

        # 4. Duplicate problems cannot enter the queue
        ingest_candidates_and_rebalance([_make_prob(1), _make_prob(2)], db_path=db)
        dash_dup = get_practice_dashboard(db_path=db)
        ids = [x["id"] for x in dash_dup["active"]]
        assert len(ids) == len(set(ids)) == 20

        # 1. Solving a question immediately promotes a replacement
        first_id = dash_dup["active"][0]["id"]
        dash_after_solve = update_problem_status_tx(first_id, status="solved", notes="Used binary search", db_path=db)
        assert dash_after_solve["active_count"] == 20
        assert len(dash_after_solve["solved_history"]) == 1
        assert dash_after_solve["solved_history"][0]["id"] == first_id
        assert dash_after_solve["solved_history"][0]["notes"] == "Used binary search"
        assert first_id not in {x["id"] for x in dash_after_solve["active"]}

        # 2. Skipping a question immediately promotes a replacement
        second_id = dash_after_solve["active"][0]["id"]
        dash_after_skip = update_problem_status_tx(second_id, status="skipped", db_path=db)
        assert dash_after_skip["active_count"] == 20
        assert len(dash_after_skip["skipped_history"]) == 1
        assert dash_after_skip["skipped_history"][0]["id"] == second_id
        assert second_id not in {x["id"] for x in dash_after_skip["active"]}

        # 3. An In Progress question cannot be evicted
        lowest_id = dash_after_skip["active"][-1]["id"]
        update_problem_status_tx(lowest_id, status="in_progress", db_path=db)
        super_cand = _make_prob(999, tags=["dp", "graphs", "binary search", "two pointers"], diff="Medium", days_ago=0)
        ingest_candidates_and_rebalance([super_cand], db_path=db)
        dash_prot = get_practice_dashboard(db_path=db)
        assert lowest_id in {x["id"] for x in dash_prot["active"]}, "In Progress problem was evicted!"

        # 10. New relevant problem outranks older active questions, AND older high-value outranks weak newer
        db4 = Path(tmp) / "test_rank.db"
        weak_recent = [_make_prob(i, tags=["implementation"], diff="Easy", rating=800, days_ago=0) for i in range(1, 21)]
        ingest_candidates_and_rebalance(weak_recent, db_path=db4)
        older_gem = _make_prob(500, tags=["dp", "binary search", "graphs", "two pointers"], diff="Medium", days_ago=25)
        newer_weak = _make_prob(501, tags=["fft", "geometry"], diff="Hard", rating=2600, days_ago=0)
        ingest_candidates_and_rebalance([older_gem, newer_weak], db_path=db4)
        dash_rank = get_practice_dashboard(db_path=db4)
        active_ids = {x["id"] for x in dash_rank["active"]}
        assert older_gem["id"] in active_ids, "Older high-relevance problem should outrank newer weak ones!"
        assert newer_weak["id"] not in active_ids, "Weak CP-only problem should not enter queue!"

        # 6. A failed transaction does not corrupt queue membership
        before_ids = [x["id"] for x in get_practice_dashboard(db_path=db)["active"]]
        conn = get_connection(db)
        try:
            with write_tx(conn):
                conn.execute("DELETE FROM queue_slots")
                raise RuntimeError("Simulated mid-tx failure")
        except RuntimeError:
            pass
        finally:
            conn.close()
        after_ids = [x["id"] for x in get_practice_dashboard(db_path=db)["active"]]
        assert before_ids == after_ids, "Failed transaction corrupted queue!"

        # 9. Progress survives application restart (fresh DB connection read)
        reloaded = get_practice_dashboard(db_path=db)
        assert len(reloaded["solved_history"]) == 1
        assert reloaded["solved_history"][0]["notes"] == "Used binary search"
        assert any(x["id"] == lowest_id and x["status"] == "in_progress" for x in reloaded["active"])

        # 7. A queue with fewer than 20 questions is replenished when candidates exist
        db2 = Path(tmp) / "test_replenish.db"
        ingest_candidates_and_rebalance([_make_prob(i) for i in range(1, 16)], db_path=db2)
        assert get_practice_dashboard(db_path=db2)["active_count"] == 15
        ingest_candidates_and_rebalance([_make_prob(i) for i in range(16, 25)], db_path=db2)
        assert get_practice_dashboard(db_path=db2)["active_count"] == 20

        # 5. One platform failing does not break other platforms
        db3 = Path(tmp) / "test_partial.db"
        async def ok_cf(*_a, **_kw): return ([_make_prob(1, "Codeforces")], 1, 0, None)
        async def fail_ac(*_a, **_kw): return ([], 0, 0, "Simulated AtCoder 503")
        async def ok_lc(*_a, **_kw): return ([_make_prob(2, "LeetCode")], 1, 0, None)
        async def ok_cc(*_a, **_kw): return ([], 0, 0, None)

        with (
            patch("practice_service.fetch_codeforces_problems", side_effect=ok_cf),
            patch("practice_service.fetch_atcoder_problems", side_effect=fail_ac),
            patch("practice_service.fetch_leetcode_problems", side_effect=ok_lc),
            patch("practice_service.fetch_codechef_problems", side_effect=ok_cc),
        ):
            res3 = asyncio.run(refresh_practice_queue(db_path=db3))
            assert res3["active_count"] == 2
            assert res3["sync_status"]["AtCoder"]["ok"] is False
            assert res3["sync_status"]["Codeforces"]["ok"] is True

    print("ALL 10 REQUIRED TEST SCENARIOS PASSED!")


if __name__ == "__main__":
    run_tests()
