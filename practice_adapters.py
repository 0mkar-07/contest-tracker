"""Independent platform adapters with verified contest-to-problem mappings and strict validation."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from bs4 import BeautifulSoup

from fetchers import DEFAULT_HEADERS, parse_flexible_time, to_iso_utc

logger = logging.getLogger("practice.adapters")

_MEM_CACHE: dict[str, tuple[float, Any]] = {}
_CACHE_TTL = 1800.0  # 30 minutes


def normalize_difficulty(platform: str, raw_rating: int | None, raw_difficulty: str | None) -> str:
    """Platform-specific difficulty normalization (never assumes ratings are directly comparable)."""
    if raw_difficulty:
        d = raw_difficulty.strip().lower()
        if d in ("easy", "medium", "hard"):
            return d.capitalize()
    if raw_rating is None:
        return "Unknown"
    if platform == "Codeforces":
        if raw_rating <= 1100:
            return "Easy"
        if raw_rating <= 1700:
            return "Medium"
        return "Hard"
    if platform == "AtCoder":
        if raw_rating < 800:
            return "Easy"
        if raw_rating < 1600:
            return "Medium"
        return "Hard"
    if platform == "LeetCode":
        if raw_rating < 1500:
            return "Easy"
        if raw_rating < 2100:
            return "Medium"
        return "Hard"
    return "Unknown"


def validate_candidates(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """Validate required fields, URL format, and contest date consistency; reject invalid records."""
    valid: list[dict[str, Any]] = []
    rejected = 0
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    future_limit = datetime.now(timezone.utc) + timedelta(days=1)

    for p in items:
        pid = (p.get("id") or "").strip()
        cid = (p.get("contest_id") or "").strip()
        cname = (p.get("contest_name") or "").strip()
        title = (p.get("title") or "").strip()
        url = (p.get("url") or "").strip()
        cdate = (p.get("contest_date_utc") or "").strip()

        if not pid or not cid or not cname or not title or not url.startswith("https://"):
            rejected += 1
            continue
        if pid in seen_ids or url in seen_urls:
            rejected += 1
            continue
        if cdate:
            try:
                dt = datetime.fromisoformat(cdate.replace("Z", "+00:00"))
                if dt > future_limit:
                    rejected += 1
                    continue
            except Exception:
                rejected += 1
                continue

        seen_ids.add(pid)
        seen_urls.add(url)
        valid.append(p)

    return valid, rejected


async def _get_with_backoff(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    retries: int = 2,
    **kwargs: Any,
) -> httpx.Response:
    delay = 0.8
    last_exc: Exception | None = None
    for attempt in range(retries + 1):
        try:
            resp = await client.request(method, url, **kwargs)
            if resp.status_code in (429, 502, 503, 504) and attempt < retries:
                await asyncio.sleep(delay)
                delay *= 2
                continue
            resp.raise_for_status()
            return resp
        except Exception as exc:
            last_exc = exc
            if attempt < retries:
                await asyncio.sleep(delay)
                delay *= 2
            else:
                raise
    raise last_exc  # pragma: no cover


async def _fetch_cached_json(client: httpx.AsyncClient, key: str, url: str) -> Any:
    now = time.monotonic()
    cached = _MEM_CACHE.get(key)
    if cached and (now - cached[0]) < _CACHE_TTL:
        return cached[1]
    resp = await _get_with_backoff(client, "GET", url, headers={**DEFAULT_HEADERS, "Accept-Encoding": "gzip"})
    data = resp.json()
    _MEM_CACHE[key] = (now, data)
    return data


async def fetch_codeforces_problems(
    client: httpx.AsyncClient,
    contest_limit: int = 10,
    contest_offset: int = 0,
) -> tuple[list[dict[str, Any]], int, int, str | None]:
    """Fetch problems from finished Codeforces contests using official API."""
    try:
        c_resp, p_resp = await asyncio.gather(
            _get_with_backoff(client, "GET", "https://codeforces.com/api/contest.list?gym=false"),
            _get_with_backoff(client, "GET", "https://codeforces.com/api/problemset.problems"),
        )
        c_data = c_resp.json()
        p_data = p_resp.json()
        if c_data.get("status") != "OK" or p_data.get("status") != "OK":
            raise RuntimeError("Codeforces API returned non-OK status")

        finished = [
            c for c in c_data.get("result", [])
            if c.get("phase") == "FINISHED" and c.get("startTimeSeconds")
        ]
        finished.sort(key=lambda x: x["startTimeSeconds"], reverse=True)
        target_contests = finished[contest_offset : contest_offset + contest_limit]
        contest_map = {c["id"]: c for c in target_contests}

        raw_out: list[dict[str, Any]] = []
        for prob in p_data.get("result", {}).get("problems", []):
            cid = prob.get("contestId")
            if cid not in contest_map:
                continue
            idx = (prob.get("index") or "").strip()
            name = (prob.get("name") or "").strip()
            c_meta = contest_map[cid]
            end_ts = c_meta["startTimeSeconds"] + c_meta.get("durationSeconds", 0)
            c_date = to_iso_utc(datetime.fromtimestamp(end_ts, tz=timezone.utc))
            rating = prob.get("rating")
            tags = [str(t) for t in prob.get("tags", []) if t]
            raw_out.append({
                "id": f"codeforces:{cid}:{idx}",
                "platform": "Codeforces",
                "contest_id": f"cf:{cid}",
                "contest_name": c_meta.get("name", f"Codeforces {cid}"),
                "contest_date_utc": c_date,
                "problem_index": idx,
                "title": f"{idx}. {name}" if idx else name,
                "url": f"https://codeforces.com/contest/{cid}/problem/{idx}",
                "raw_rating": int(rating) if isinstance(rating, (int, float)) else None,
                "raw_difficulty": None,
                "difficulty_bucket": normalize_difficulty("Codeforces", rating, None),
                "tags": tags,
                "description_snippet": "",
            })
        valid, rejected = validate_candidates(raw_out)
        return valid, len(target_contests), rejected, None
    except Exception as exc:
        logger.warning("Codeforces adapter error: %s", exc)
        return [], 0, 0, str(exc)


async def fetch_atcoder_problems(
    client: httpx.AsyncClient,
    contest_limit: int = 10,
    contest_offset: int = 0,
) -> tuple[list[dict[str, Any]], int, int, str | None]:
    """Fetch problems from AtCoder Problems (community-maintained API, rate-limit respected)."""
    try:
        contests_raw = await _fetch_cached_json(
            client, "ac_contests", "https://kenkoooo.com/atcoder/resources/contests.json"
        )
        await asyncio.sleep(0.2)
        problems_raw = await _fetch_cached_json(
            client, "ac_problems", "https://kenkoooo.com/atcoder/resources/problems.json"
        )
        await asyncio.sleep(0.2)
        models_raw = await _fetch_cached_json(
            client, "ac_models", "https://kenkoooo.com/atcoder/resources/problem-models.json"
        )

        now_ts = int(time.time())
        finished = [
            c for c in contests_raw
            if c.get("start_epoch_second") and (c["start_epoch_second"] + c.get("duration_second", 0)) < now_ts
        ]
        finished.sort(key=lambda x: x["start_epoch_second"], reverse=True)
        target_contests = finished[contest_offset : contest_offset + contest_limit]
        contest_map = {c["id"]: c for c in target_contests}

        raw_out: list[dict[str, Any]] = []
        for prob in problems_raw:
            cid = prob.get("contest_id")
            if cid not in contest_map:
                continue
            pid = (prob.get("id") or "").strip()
            title = (prob.get("title") or prob.get("name") or "").strip()
            p_idx = (prob.get("problem_index") or "").strip()
            c_meta = contest_map[cid]
            end_ts = c_meta["start_epoch_second"] + c_meta.get("duration_second", 0)
            c_date = to_iso_utc(datetime.fromtimestamp(end_ts, tz=timezone.utc))
            model = models_raw.get(pid) or {}
            diff_val = model.get("difficulty")
            raw_rating = int(round(diff_val)) if isinstance(diff_val, (int, float)) else None
            raw_out.append({
                "id": f"atcoder:{pid}",
                "platform": "AtCoder",
                "contest_id": f"ac:{cid}",
                "contest_name": c_meta.get("title", cid),
                "contest_date_utc": c_date,
                "problem_index": p_idx,
                "title": title,
                "url": f"https://atcoder.jp/contests/{cid}/tasks/{pid}",
                "raw_rating": raw_rating,
                "raw_difficulty": None,
                "difficulty_bucket": normalize_difficulty("AtCoder", raw_rating, None),
                "tags": [],
                "description_snippet": "",
            })
        valid, rejected = validate_candidates(raw_out)
        return valid, len(target_contests), rejected, None
    except Exception as exc:
        logger.warning("AtCoder adapter error: %s", exc)
        return [], 0, 0, str(exc)


def _clean_html_snippet(html_str: str, max_len: int = 280) -> str:
    if not html_str:
        return ""
    text = BeautifulSoup(html_str, "html.parser").get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_len]


async def _fetch_lc_question_detail(
    client: httpx.AsyncClient,
    slug: str,
    headers: dict[str, str],
    sem: asyncio.Semaphore,
) -> dict[str, Any] | None:
    async with sem:
        q = {
            "query": (
                "query($slug: String!) { "
                "question(titleSlug: $slug) { "
                "questionId title titleSlug difficulty isPaidOnly topicTags { name } content "
                "} }"
            ),
            "variables": {"slug": slug},
        }
        try:
            resp = await _get_with_backoff(client, "POST", "https://leetcode.com/graphql", json=q, headers=headers)
            return resp.json().get("data", {}).get("question")
        except Exception:
            return None


async def fetch_leetcode_problems(
    client: httpx.AsyncClient,
    contest_limit: int = 10,
    contest_offset: int = 0,
) -> tuple[list[dict[str, Any]], int, int, str | None]:
    """Fetch verified LeetCode contest-to-problem mappings via Zerotrac + LeetCode GraphQL (never guessed)."""
    headers = {
        **DEFAULT_HEADERS,
        "Content-Type": "application/json",
        "Referer": "https://leetcode.com/contest/",
        "Origin": "https://leetcode.com",
    }
    try:
        # 1. Exact verified contest_slug + problem_index mapping from Zerotrac
        zt_data = await _fetch_cached_json(
            client, "lc_zerotrac", "https://zerotrac.github.io/leetcode_problem_rating/data.json"
        )
        # 2. Fetch pastContests (pages 1..2) for exact contest startTime timestamps
        contest_times: dict[str, str] = {}
        for page in (1, 2, 3):
            past_q = {
                "query": (
                    "query($pageNo: Int, $numPerPage: Int) { "
                    "pastContests(pageNo: $pageNo, numPerPage: $numPerPage) { "
                    "data { title titleSlug startTime duration } } }"
                ),
                "variables": {"pageNo": page, "numPerPage": 20},
            }
            r_past = await _get_with_backoff(client, "POST", "https://leetcode.com/graphql", json=past_q, headers=headers)
            for c in r_past.json().get("data", {}).get("pastContests", {}).get("data", []):
                slug = c.get("titleSlug")
                st = c.get("startTime")
                dur = c.get("duration") or 5400
                if slug and st:
                    contest_times[slug] = to_iso_utc(datetime.fromtimestamp(st + dur, tz=timezone.utc))

        # Order contests newest-first by max problem ID in each ContestSlug
        contest_max_id: dict[str, int] = {}
        for row in zt_data:
            cslug = row.get("ContestSlug")
            rid = int(row.get("ID") or 0)
            if cslug and rid > contest_max_id.get(cslug, 0):
                contest_max_id[cslug] = rid

        ordered_contests = sorted(contest_max_id.keys(), key=lambda s: contest_max_id[s], reverse=True)
        target_contests = ordered_contests[contest_offset : contest_offset + contest_limit]
        target_set = set(target_contests)

        candidates = [r for r in zt_data if r.get("ContestSlug") in target_set]
        # Enrich with verified difficulty, topicTags, and description snippet from LeetCode GraphQL
        sem = asyncio.Semaphore(8)
        details = await asyncio.gather(
            *(_fetch_lc_question_detail(client, r["TitleSlug"], headers, sem) for r in candidates if r.get("TitleSlug"))
        )
        detail_map = {d["titleSlug"]: d for d in details if d and d.get("titleSlug")}

        raw_out: list[dict[str, Any]] = []
        for r in candidates:
            slug = (r.get("TitleSlug") or "").strip()
            cslug = (r.get("ContestSlug") or "").strip()
            cname = (r.get("ContestID_en") or "").strip()
            p_idx = (r.get("ProblemIndex") or "").strip()
            title = (r.get("Title") or "").strip()
            rating = int(round(r["Rating"])) if isinstance(r.get("Rating"), (int, float)) else None
            det = detail_map.get(slug)
            if det and det.get("isPaidOnly"):
                continue

            diff = det.get("difficulty") if det else None
            tags = [t["name"] for t in det.get("topicTags", []) if t.get("name")] if det else []
            snippet = _clean_html_snippet(det.get("content", "")) if det else ""
            c_date = contest_times.get(cslug, "")
            # If contest date isn't in first 60 pastContests, estimate cannot be fabricated; keep empty or skip if needed
            if not c_date:
                # Fetch exact contest date? Leave empty string (validates cleanly without fabricating)
                c_date = ""

            raw_out.append({
                "id": f"leetcode:{slug}",
                "platform": "LeetCode",
                "contest_id": f"lc:{cslug}",
                "contest_name": cname,
                "contest_date_utc": c_date,
                "problem_index": p_idx,
                "title": title,
                "url": f"https://leetcode.com/problems/{slug}/",
                "raw_rating": rating,
                "raw_difficulty": diff,
                "difficulty_bucket": normalize_difficulty("LeetCode", rating, diff),
                "tags": tags,
                "description_snippet": snippet,
            })

        valid, rejected = validate_candidates(raw_out)
        return valid, len(target_contests), rejected, None
    except Exception as exc:
        logger.warning("LeetCode adapter error: %s", exc)
        return [], 0, 0, str(exc)


async def fetch_codechef_problems(
    client: httpx.AsyncClient,
    contest_limit: int = 10,
    contest_offset: int = 0,
) -> tuple[list[dict[str, Any]], int, int, str | None]:
    """Fetch problems from past CodeChef contests (handles unofficial/division endpoints gracefully)."""
    try:
        r_list = await _get_with_backoff(client, "GET", "https://www.codechef.com/api/list/contests/all")
        past = r_list.json().get("past_contests", [])
        target_contests = past[contest_offset : contest_offset + contest_limit]
        raw_out: list[dict[str, Any]] = []

        for c_meta in target_contests:
            code = (c_meta.get("contest_code") or "").strip()
            if not code:
                continue
            end_dt = parse_flexible_time(c_meta.get("contest_end_date_iso"))
            if not end_dt:
                continue
            c_date = to_iso_utc(end_dt)

            probs_dict: dict[str, Any] = {}
            for candidate_code in (code, f"{code}B", f"{code}A"):
                try:
                    r_c = await client.get(f"https://www.codechef.com/api/contests/{candidate_code}")
                    if r_c.status_code != 200:
                        continue
                    p = r_c.json().get("problems")
                    if isinstance(p, dict) and p:
                        probs_dict.update(p)
                        break
                except Exception:
                    continue

            for idx_num, (pcode, pinfo) in enumerate(probs_dict.items(), start=1):
                if not isinstance(pinfo, dict):
                    continue
                pname = (pinfo.get("name") or pcode).strip()
                raw_out.append({
                    "id": f"codechef:{pcode}",
                    "platform": "CodeChef",
                    "contest_id": f"cc:{code}",
                    "contest_name": c_meta.get("contest_name", code),
                    "contest_date_utc": c_date,
                    "problem_index": f"P{idx_num}",
                    "title": pname,
                    "url": f"https://www.codechef.com/problems/{pcode}",
                    "raw_rating": None,
                    "raw_difficulty": None,
                    "difficulty_bucket": "Unknown",
                    "tags": [],
                    "description_snippet": "",
                })
        valid, rejected = validate_candidates(raw_out)
        return valid, len(target_contests), rejected, None
    except Exception as exc:
        logger.warning("CodeChef adapter error: %s", exc)
        return [], 0, 0, str(exc)
