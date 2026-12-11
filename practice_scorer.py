"""Internship-oriented 100-point scoring and metadata-backed explanation engine."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any

ALGO_VERSION = "v1.0"

# Canonical OA / Interview topic groups mapped from platform tags
TOPIC_ALIASES: dict[str, set[str]] = {
    "Arrays & Strings": {"array", "arrays", "string", "strings"},
    "Hashing": {"hash table", "hashing", "hash", "data structures"},
    "Two Pointers & Sliding Window": {"two pointers", "sliding window"},
    "Binary Search": {"binary search", "ternary search"},
    "Prefix Sums": {"prefix sum", "prefix sums"},
    "Stack & Queue": {"stack", "queue", "monotonic stack", "monotonic queue"},
    "Linked Lists": {"linked list"},
    "Binary Trees & BST": {"tree", "trees", "binary tree", "binary search tree", "bst"},
    "Graphs": {"graph", "graphs", "dfs and similar", "dfs", "bfs", "breadth-first search", "depth-first search", "shortest paths", "topological sort", "union find", "dsu"},
    "Heaps & Priority Queues": {"heap (priority queue)", "priority queue", "heap"},
    "Greedy": {"greedy"},
    "Dynamic Programming": {"dp", "dynamic programming", "memoization"},
    "Math & Number Theory": {"math", "number theory", "combinatorics", "bit manipulation", "bitmasks"},
}

HIGH_OA_TOPICS = {
    "Arrays & Strings",
    "Hashing",
    "Two Pointers & Sliding Window",
    "Binary Search",
    "Prefix Sums",
    "Stack & Queue",
    "Linked Lists",
    "Binary Trees & BST",
    "Graphs",
    "Heaps & Priority Queues",
    "Greedy",
    "Dynamic Programming",
}

CP_NICHE_TAGS = {
    "fft",
    "2-sat",
    "interactive",
    "geometry",
    "flows",
    "matrices",
    "probabilities",
    "games",
    "expression parsing",
    "chinese remainder theorem",
    "meet-in-the-middle",
}


def extract_canonical_topics(tags: list[str]) -> list[str]:
    norm = {t.strip().lower() for t in tags if t}
    matched: list[str] = []
    for canonical, aliases in TOPIC_ALIASES.items():
        if norm & aliases:
            matched.append(canonical)
    return matched


def score_problem(
    problem: dict[str, Any],
    active_topic_counts: dict[str, int] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Evaluate a problem out of 100 with stored component breakdown and verified explanations."""
    now = now or datetime.now(timezone.utc)
    active_topic_counts = active_topic_counts or {}

    tags: list[str] = problem.get("tags") or []
    norm_tags = {t.strip().lower() for t in tags if t}
    topics = extract_canonical_topics(tags)
    diff_bucket = problem.get("difficulty_bucket") or "Unknown"
    raw_rating = problem.get("raw_rating")
    platform = problem.get("platform", "")

    # 1. OA & Interview Relevance (35%)
    oa_hits = [t for t in topics if t in HIGH_OA_TOPICS]
    niche_hits = norm_tags & CP_NICHE_TAGS
    if oa_hits:
        oa_relevance = min(35.0, 21.0 + len(oa_hits) * 5.0)
    elif topics:
        oa_relevance = 19.0
    elif tags:
        oa_relevance = 14.0
    else:
        # Platform without public tags (e.g., AtCoder/CodeChef): use difficulty suitability conservatively
        oa_relevance = 18.0 if diff_bucket == "Medium" else (15.0 if diff_bucket == "Easy" else 13.0)

    if niche_hits and not oa_hits:
        oa_relevance = max(4.0, oa_relevance - 10.0)
    elif niche_hits:
        oa_relevance = max(8.0, oa_relevance - 4.0)

    # 2. DSA & Algorithmic Value (25%)
    core_patterns = {"Dynamic Programming", "Graphs", "Binary Search", "Two Pointers & Sliding Window", "Binary Trees & BST", "Heaps & Priority Queues"}
    core_hits = [t for t in topics if t in core_patterns]
    if len(topics) >= 2:
        dsa_value = min(25.0, 17.0 + len(core_hits) * 3.0 + len(topics) * 1.0)
    elif len(topics) == 1:
        dsa_value = 18.0 if core_hits else 14.0
    else:
        dsa_value = 11.0 if diff_bucket in ("Easy", "Medium") else 9.0

    # 3. Difficulty Suitability (20%)
    if diff_bucket == "Medium":
        difficulty_score = 20.0
    elif diff_bucket == "Hard":
        # High-rated problems with strong DSA concepts remain valuable
        if raw_rating is not None and ((platform == "Codeforces" and raw_rating > 2300) or (platform == "AtCoder" and raw_rating > 2200)):
            difficulty_score = 13.0 if core_hits else 7.0
        else:
            difficulty_score = 16.5 if core_hits else 14.0
    elif diff_bucket == "Easy":
        difficulty_score = 14.5
    else:
        difficulty_score = 11.0

    # 4. Topic Coverage Contribution (10%)
    if topics:
        min_count = min(active_topic_counts.get(t, 0) for t in topics)
        topic_coverage = max(2.0, min(10.0, 10.0 - min_count * 1.5))
    else:
        topic_coverage = 4.0

    # 5. Contest Recency (10%) — gentle decay so older high-value problems outrank weak newer ones
    recency_score = 5.0
    c_date_str = problem.get("contest_date_utc")
    if c_date_str:
        try:
            c_dt = datetime.fromisoformat(c_date_str.replace("Z", "+00:00"))
            days_old = max(0.0, (now - c_dt).total_seconds() / 86400.0)
            recency_score = round(10.0 * math.exp(-days_old / 60.0), 2)
        except Exception:
            pass

    total_score = round(min(100.0, oa_relevance + dsa_value + difficulty_score + topic_coverage + recency_score), 1)

    # Specific, metadata- and description-backed explanation (never fabricates unverified topics)
    reasons: list[str] = []
    p_idx = (problem.get("problem_index") or "").strip()
    idx_label = f" ({p_idx})" if p_idx else ""

    if tags:
        shown_tags = ", ".join(tags[:4])
        if oa_hits:
            reasons.append(f"Tests {shown_tags} — directly relevant to {', '.join(oa_hits[:2])} OA patterns.")
        else:
            reasons.append(f"Verified topics: {shown_tags}.")
    else:
        reasons.append(f"Selected from {problem.get('contest_name', platform)}{idx_label} (topic tags not published by {platform}).")

    if diff_bucket != "Unknown":
        rating_note = f" (rating {raw_rating})" if raw_rating is not None else ""
        reasons.append(f"{diff_bucket} difficulty{rating_note} suited for internship problem-solving practice.")

    desc = (problem.get("description_snippet") or "").strip()
    if desc:
        short_desc = desc[:135].rstrip(" .,;:") + ("..." if len(desc) > 135 else "")
        reasons.append(f"Problem focus: \"{short_desc}\"")
    elif len(topics) >= 2:
        reasons.append(f"Combines {topics[0]} and {topics[1]} for multi-step complexity & edge-case practice.")

    return {
        "algo_version": ALGO_VERSION,
        "total_score": total_score,
        "oa_relevance": round(oa_relevance, 1),
        "dsa_value": round(dsa_value, 1),
        "difficulty_score": round(difficulty_score, 1),
        "topic_coverage": round(topic_coverage, 1),
        "recency_score": round(recency_score, 1),
        "explanation": reasons[:3],
        "canonical_topics": topics,
    }
