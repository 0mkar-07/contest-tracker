"""Contest fetchers for built-in platforms and user-defined custom platforms."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from dateutil import parser as date_parser

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "en-US,en;q=0.9",
}


def to_iso_utc(dt: datetime) -> str:
    """Convert a datetime (naive assumed UTC) to ISO-8601 UTC string."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_flexible_time(value: Any) -> datetime | None:
    """Parse unix timestamps (sec or ms) or ISO/human date strings into UTC datetime."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.strip().isdigit()):
        num = float(value)
        if num > 1e12:  # milliseconds
            num /= 1000.0
        return datetime.fromtimestamp(num, tz=timezone.utc)
    try:
        dt = date_parser.parse(str(value).strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def parse_duration_seconds(value: Any, default: int = 7200) -> int:
    """Parse duration from seconds, minutes, or 'HH:MM' strings."""
    if value is None or value == "":
        return default
    if isinstance(value, (int, float)):
        v = int(value)
        return v * 60 if 0 < v <= 600 else v
    s = str(value).strip()
    if s.isdigit():
        v = int(s)
        return v * 60 if 0 < v <= 600 else v
    m = re.match(r"^(\d+):(\d{1,2})$", s)
    if m:
        return int(m.group(1)) * 3600 + int(m.group(2)) * 60
    return default


def extract_nested(obj: Any, path: str) -> Any:
    """Extract a value from nested dicts/lists using dot notation."""
    if not path:
        return obj
    cur = obj
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            idx = int(part)
            cur = cur[idx] if 0 <= idx < len(cur) else None
        else:
            return None
        if cur is None:
            return None
    return cur


def make_contest(
    platform_id: str,
    platform_name: str,
    color: str,
    title: str,
    start_dt: datetime,
    duration_sec: int,
    url: str,
    end_dt: datetime | None = None,
) -> dict[str, Any]:
    """Build a normalized contest dictionary."""
    if end_dt is None:
        end_dt = start_dt + timedelta(seconds=max(duration_sec, 0))
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", title.lower()).strip("-")[:48]
    return {
        "id": f"{platform_id}:{int(start_dt.timestamp())}:{slug}",
        "platform_id": platform_id,
        "platform": platform_name,
        "color": color,
        "title": title.strip(),
        "start_utc": to_iso_utc(start_dt),
        "end_utc": to_iso_utc(end_dt),
        "duration_sec": int(max(duration_sec, 0)),
        "url": url.strip(),
    }


async def fetch_codeforces(client: httpx.AsyncClient, meta: dict[str, Any]) -> list[dict[str, Any]]:
    resp = await client.get("https://codeforces.com/api/contest.list?gym=false")
    resp.raise_for_status()
    data = resp.json()
    if data.get("status") != "OK":
        raise RuntimeError(data.get("comment", "Codeforces API error"))

    contests: list[dict[str, Any]] = []
    for item in data.get("result", []):
        if item.get("phase") not in ("BEFORE", "CODING"):
            continue
        start_ts = item.get("startTimeSeconds")
        if not start_ts:
            continue
        start_dt = datetime.fromtimestamp(start_ts, tz=timezone.utc)
        dur = int(item.get("durationSeconds", 7200))
        cid = item["id"]
        contests.append(
            make_contest(
                platform_id="codeforces",
                platform_name=meta.get("name", "Codeforces"),
                color=meta.get("color", "#3b82f6"),
                title=item.get("name", f"Codeforces Contest {cid}"),
                start_dt=start_dt,
                duration_sec=dur,
                url=f"https://codeforces.com/contest/{cid}",
            )
        )
    return contests


async def fetch_leetcode(client: httpx.AsyncClient, meta: dict[str, Any]) -> list[dict[str, Any]]:
    query = """
    query upcomingContests {
      upcomingContests {
        title
        titleSlug
        startTime
        duration
      }
    }
    """
    resp = await client.post(
        "https://leetcode.com/graphql",
        json={"query": query},
        headers={
            **DEFAULT_HEADERS,
            "Content-Type": "application/json",
            "Referer": "https://leetcode.com/contest/",
            "Origin": "https://leetcode.com",
        },
    )
    resp.raise_for_status()
    data = resp.json()
    items = data.get("data", {}).get("upcomingContests", [])
    contests: list[dict[str, Any]] = []
    for item in items:
        start_ts = item.get("startTime")
        if not start_ts:
            continue
        start_dt = datetime.fromtimestamp(start_ts, tz=timezone.utc)
        dur = int(item.get("duration", 5400))
        slug = item.get("titleSlug", "")
        contests.append(
            make_contest(
                platform_id="leetcode",
                platform_name=meta.get("name", "LeetCode"),
                color=meta.get("color", "#f59e0b"),
                title=item.get("title", "LeetCode Contest"),
                start_dt=start_dt,
                duration_sec=dur,
                url=f"https://leetcode.com/contest/{slug}" if slug else "https://leetcode.com/contest/",
            )
        )
    return contests


async def fetch_codechef(client: httpx.AsyncClient, meta: dict[str, Any]) -> list[dict[str, Any]]:
    resp = await client.get("https://www.codechef.com/api/list/contests/all")
    resp.raise_for_status()
    data = resp.json()
    contests: list[dict[str, Any]] = []
    for bucket in ("present_contests", "future_contests"):
        for item in data.get(bucket, []):
            start_dt = parse_flexible_time(item.get("contest_start_date_iso"))
            if not start_dt:
                continue
            end_dt = parse_flexible_time(item.get("contest_end_date_iso"))
            dur = int(item.get("contest_duration", 120)) * 60
            if end_dt:
                dur = int((end_dt - start_dt).total_seconds())
            code = item.get("contest_code", "")
            contests.append(
                make_contest(
                    platform_id="codechef",
                    platform_name=meta.get("name", "CodeChef"),
                    color=meta.get("color", "#a855f7"),
                    title=item.get("contest_name", code),
                    start_dt=start_dt,
                    duration_sec=dur,
                    url=f"https://www.codechef.com/{code}" if code else "https://www.codechef.com/contests",
                    end_dt=end_dt,
                )
            )
    return contests


async def fetch_atcoder(client: httpx.AsyncClient, meta: dict[str, Any]) -> list[dict[str, Any]]:
    resp = await client.get("https://atcoder.jp/contests/")
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")
    contests: list[dict[str, Any]] = []
    seen_urls: set[str] = set()

    for table_id in ("contest-table-action", "contest-table-upcoming"):
        table = soup.select_one(f"#{table_id} tbody")
        if not table:
            continue
        for row in table.select("tr"):
            cols = row.select("td")
            if len(cols) < 3:
                continue
            time_el = cols[0].select_one("time")
            link_el = cols[1].select_one("a")
            if not time_el or not link_el:
                continue
            start_dt = parse_flexible_time(time_el.get_text(strip=True))
            if not start_dt:
                continue
            href = link_el.get("href", "")
            full_url = urljoin("https://atcoder.jp", href)
            if full_url in seen_urls:
                continue
            seen_urls.add(full_url)
            dur = parse_duration_seconds(cols[2].get_text(strip=True), default=6000)
            contests.append(
                make_contest(
                    platform_id="atcoder",
                    platform_name=meta.get("name", "AtCoder"),
                    color=meta.get("color", "#10b981"),
                    title=link_el.get_text(strip=True),
                    start_dt=start_dt,
                    duration_sec=dur,
                    url=full_url,
                )
            )
    return contests


async def fetch_custom_platform(client: httpx.AsyncClient, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    """Fetch contests from a user-defined custom platform (json, html, rss, ics)."""
    kind = cfg.get("type", "json").lower()
    pid = cfg["id"]
    name = cfg["name"]
    color = cfg.get("color", "#06b6d4")
    url = cfg["url"]
    base_url = cfg.get("base_url") or url
    now = datetime.now(timezone.utc)

    resp = await client.get(url)
    resp.raise_for_status()
    contests: list[dict[str, Any]] = []

    if kind == "json":
        payload = resp.json()
        items = extract_nested(payload, cfg.get("items_path", ""))
        if not isinstance(items, list):
            raise ValueError("JSON items_path did not resolve to a list")
        for item in items:
            if not isinstance(item, dict):
                continue
            title = str(extract_nested(item, cfg.get("title_field", "title")) or "").strip()
            start_dt = parse_flexible_time(extract_nested(item, cfg.get("start_field", "start_time")))
            if not title or not start_dt:
                continue
            dur = parse_duration_seconds(extract_nested(item, cfg.get("duration_field", "")), default=7200)
            raw_link = str(extract_nested(item, cfg.get("url_field", "url")) or url)
            full_link = urljoin(base_url, raw_link)
            end_dt = start_dt + timedelta(seconds=dur)
            if end_dt < now - timedelta(hours=1):
                continue
            contests.append(make_contest(pid, name, color, title, start_dt, dur, full_link, end_dt))

    elif kind == "html":
        soup = BeautifulSoup(resp.text, "html.parser")
        rows = soup.select(cfg.get("row_selector", "tr"))
        title_sel = cfg.get("title_selector", "a")
        time_sel = cfg.get("time_selector", "time")
        link_sel = cfg.get("link_selector") or title_sel
        for row in rows:
            t_el = row.select_one(title_sel)
            time_el = row.select_one(time_sel)
            if not t_el or not time_el:
                continue
            title = t_el.get_text(" ", strip=True)
            time_raw = time_el.get("datetime") or time_el.get_text(" ", strip=True)
            start_dt = parse_flexible_time(time_raw)
            if not title or not start_dt:
                continue
            l_el = row.select_one(link_sel) or row.select_one("a")
            href = l_el.get("href") if l_el else url
            full_link = urljoin(base_url, href or url)
            end_dt = start_dt + timedelta(hours=2)
            if end_dt < now - timedelta(hours=1):
                continue
            contests.append(make_contest(pid, name, color, title, start_dt, 7200, full_link, end_dt))

    elif kind == "rss":
        root = ET.fromstring(resp.text)
        # Support RSS 2.0 (<item>) and Atom (<entry>)
        items = root.findall(".//item") or root.findall(".//{http://www.w3.org/2005/Atom}entry")
        for item in items:
            title_el = item.find("title") or item.find("{http://www.w3.org/2005/Atom}title")
            link_el = item.find("link") or item.find("{http://www.w3.org/2005/Atom}link")
            date_el = (
                item.find("pubDate")
                or item.find("{http://www.w3.org/2005/Atom}published")
                or item.find("{http://www.w3.org/2005/Atom}updated")
            )
            if title_el is None or date_el is None:
                continue
            title = (title_el.text or "").strip()
            start_dt = parse_flexible_time(date_el.text)
            if not title or not start_dt:
                continue
            href = ""
            if link_el is not None:
                href = link_el.attrib.get("href") or (link_el.text or "")
            full_link = urljoin(base_url, href.strip() or url)
            end_dt = start_dt + timedelta(hours=2)
            if end_dt < now - timedelta(hours=1):
                continue
            contests.append(make_contest(pid, name, color, title, start_dt, 7200, full_link, end_dt))

    elif kind == "ics":
        # Unfold RFC 5545 folded lines
        unfolded = re.sub(r"\r?\n[ \t]", "", resp.text)
        events = re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", unfolded, flags=re.DOTALL)
        for block in events:
            fields: dict[str, str] = {}
            for line in block.splitlines():
                if ":" in line:
                    k, v = line.split(":", 1)
                    k_clean = k.split(";", 1)[0].strip().upper()
                    fields[k_clean] = v.strip()
            title = fields.get("SUMMARY", "").replace("\\,", ",")
            start_dt = parse_flexible_time(fields.get("DTSTART"))
            if not title or not start_dt:
                continue
            end_dt = parse_flexible_time(fields.get("DTEND")) or (start_dt + timedelta(hours=2))
            if end_dt < now - timedelta(hours=1):
                continue
            dur = int((end_dt - start_dt).total_seconds())
            event_url = fields.get("URL") or url
            contests.append(make_contest(pid, name, color, title, start_dt, dur, event_url, end_dt))
    else:
        raise ValueError(f"Unsupported custom platform type: {kind}")

    return contests


BUILTIN_FETCHERS = {
    "codeforces": fetch_codeforces,
    "leetcode": fetch_leetcode,
    "codechef": fetch_codechef,
    "atcoder": fetch_atcoder,
}
