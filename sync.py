"""Standalone contest sync script used by both GitHub Actions and the local app."""

from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx

from fetchers import BUILTIN_FETCHERS, DEFAULT_HEADERS, fetch_custom_platform, to_iso_utc

ROOT = Path(__file__).resolve().parent
PLATFORMS_FILE = ROOT / "platforms.json"
DATA_DIR = ROOT / "data"
CONTESTS_FILE = DATA_DIR / "contests.json"


def load_platforms() -> dict[str, Any]:
    if not PLATFORMS_FILE.exists():
        return {"builtin": {}, "custom": []}
    return json.loads(PLATFORMS_FILE.read_text(encoding="utf-8"))


async def sync_all(source: str = "local") -> dict[str, Any]:
    platforms = load_platforms()
    statuses: dict[str, Any] = {}
    all_contests: list[dict[str, Any]] = []
    now = datetime.now(timezone.utc)
    now_iso = to_iso_utc(now)

    async with httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=15.0, follow_redirects=True) as client:
        tasks: list[tuple[str, str, Any]] = []

        for pid, meta in platforms.get("builtin", {}).items():
            if not meta.get("enabled", True):
                continue
            fn = BUILTIN_FETCHERS.get(pid)
            if fn:
                tasks.append((pid, meta.get("name", pid), fn(client, meta)))

        for custom in platforms.get("custom", []):
            if not custom.get("enabled", True):
                continue
            tasks.append((custom["id"], custom["name"], fetch_custom_platform(client, custom)))

        results = await asyncio.gather(*(t[2] for t in tasks), return_exceptions=True)

        for (pid, pname, _), res in zip(tasks, results):
            if isinstance(res, Exception):
                statuses[pid] = {
                    "name": pname,
                    "ok": False,
                    "count": 0,
                    "error": str(res),
                    "checked_at_utc": now_iso,
                }
            else:
                statuses[pid] = {
                    "name": pname,
                    "ok": True,
                    "count": len(res),
                    "error": None,
                    "checked_at_utc": now_iso,
                }
                all_contests.extend(res)

    # Filter out contests that ended more than 1 hour ago, then sort by start time
    cutoff = now - timedelta(hours=1)
    filtered: list[dict[str, Any]] = []
    for c in all_contests:
        try:
            end_dt = datetime.fromisoformat(c["end_utc"].replace("Z", "+00:00"))
            if end_dt >= cutoff:
                filtered.append(c)
        except Exception:
            filtered.append(c)

    filtered.sort(key=lambda c: c["start_utc"])

    # Preserve previous contests for any platform that failed this round
    if CONTESTS_FILE.exists():
        try:
            prev = json.loads(CONTESTS_FILE.read_text(encoding="utf-8"))
            failed_pids = {pid for pid, st in statuses.items() if not st["ok"]}
            if failed_pids:
                for old_c in prev.get("contests", []):
                    if old_c.get("platform_id") in failed_pids:
                        end_dt = datetime.fromisoformat(old_c["end_utc"].replace("Z", "+00:00"))
                        if end_dt >= cutoff:
                            filtered.append(old_c)
                filtered.sort(key=lambda c: c["start_utc"])
        except Exception:
            pass

    payload = {
        "synced_at_utc": now_iso,
        "source": source,
        "statuses": statuses,
        "contests": filtered,
    }

    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONTESTS_FILE.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return payload


if __name__ == "__main__":
    src = os.environ.get("SYNC_SOURCE", "local")
    result = asyncio.run(sync_all(source=src))
    print(f"Synced {len(result['contests'])} contests from {len(result['statuses'])} platforms ({src}).")
