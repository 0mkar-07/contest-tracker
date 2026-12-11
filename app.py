"""Lightweight FastAPI backend for Contest Tracker (local + Vercel cloud)."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from fetchers import DEFAULT_HEADERS, fetch_custom_platform
from practice_db import init_db
from practice_service import (
    get_practice_dashboard,
    refresh_practice_queue,
    update_problem_status_tx,
)
from sync import CONTESTS_FILE, DATA_DIR, PLATFORMS_FILE, load_platforms, sync_all

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.json"
STATIC_DIR = ROOT / "static"
IS_VERCEL = bool(os.environ.get("VERCEL"))

# Ephemeral writable paths on Vercel serverless (/tmp), local paths otherwise
RUNTIME_CONTESTS_FILE = Path("/tmp/contests.json") if IS_VERCEL else CONTESTS_FILE
RUNTIME_PLATFORMS_FILE = Path("/tmp/platforms.json") if IS_VERCEL else PLATFORMS_FILE

# Secret for HMAC-signing short-lived admin session tokens
_TOKEN_SECRET = (os.environ.get("ADMIN_TOKEN_SECRET") or os.environ.get("ADMIN_PIN") or secrets.token_hex(32)).encode()
TOKEN_TTL_SEC = 12 * 3600  # 12 hours


def get_admin_pin() -> str:
    return os.environ.get("ADMIN_PIN", "").strip()


def sign_admin_token() -> str:
    exp = int(time.time()) + TOKEN_TTL_SEC
    nonce = secrets.token_hex(8)
    payload = f"{exp}.{nonce}"
    sig = hmac.new(_TOKEN_SECRET, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_admin_token(token: str) -> bool:
    try:
        exp_str, nonce, sig = token.split(".", 2)
        if int(exp_str) < int(time.time()):
            return False
        payload = f"{exp_str}.{nonce}"
        expected = hmac.new(_TOKEN_SECRET, payload.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)
    except Exception:
        return False


def require_admin(authorization: str | None = Header(default=None)) -> None:
    if not get_admin_pin():
        raise HTTPException(status_code=503, detail="Admin PIN is not configured on the server.")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Admin authentication required.")
    token = authorization.removeprefix("Bearer ").strip()
    if not verify_admin_token(token):
        raise HTTPException(status_code=401, detail="Invalid or expired admin session.")


def load_runtime_platforms() -> dict[str, Any]:
    if IS_VERCEL and RUNTIME_PLATFORMS_FILE.exists():
        return json.loads(RUNTIME_PLATFORMS_FILE.read_text(encoding="utf-8"))
    return load_platforms()


def save_runtime_platforms(data: dict[str, Any]) -> None:
    RUNTIME_PLATFORMS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def read_cached_contests() -> dict[str, Any] | None:
    for path in (RUNTIME_CONTESTS_FILE, CONTESTS_FILE):
        if path.exists():
            try:
                return json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                continue
    return None


def is_stale(data: dict[str, Any] | None, hours: int = 6) -> bool:
    if not data or not data.get("synced_at_utc"):
        return True
    try:
        synced = datetime.fromisoformat(data["synced_at_utc"].replace("Z", "+00:00"))
        return datetime.now(timezone.utc) - synced >= timedelta(hours=hours)
    except Exception:
        return True


async def run_fresh_sync(source: str = "cloud") -> dict[str, Any]:
    if IS_VERCEL:
        # sync_all writes to CONTESTS_FILE; temporarily mirror to /tmp on Vercel
        from sync import sync_all as _sync_all
        import sync as _sync_mod

        _sync_mod.CONTESTS_FILE = RUNTIME_CONTESTS_FILE
        _sync_mod.DATA_DIR = Path("/tmp")
        if RUNTIME_PLATFORMS_FILE.exists():
            _sync_mod.PLATFORMS_FILE = RUNTIME_PLATFORMS_FILE
        return await _sync_all(source=source)
    return await sync_all(source=source)


def _seconds_until_next_practice_check() -> float:
    """Schedule around known contest end times (+15m grace) with a 6-hour fallback."""
    fallback = 6 * 3600.0
    cached = read_cached_contests()
    if not cached:
        return fallback
    now = datetime.now(timezone.utc)
    soonest = fallback
    for c in cached.get("contests", []):
        try:
            end_dt = datetime.fromisoformat(c["end_utc"].replace("Z", "+00:00"))
            trigger_dt = end_dt + timedelta(minutes=15)
            delta = (trigger_dt - now).total_seconds()
            if 30.0 < delta < soonest:
                soonest = delta
        except Exception:
            continue
    return soonest


async def background_refresher() -> None:
    """Recover missed sync on startup, then refresh on contest-end (+15m) or 6h fallback."""
    if IS_VERCEL:
        return
    init_db()
    # Startup recovery: if practice queue has never synced or is >6h stale, sync once
    try:
        dash = get_practice_dashboard()
        last = dash.get("last_updated_utc")
        stale = True
        if last:
            dt = datetime.fromisoformat(last.replace("Z", "+00:00"))
            stale = (datetime.now(timezone.utc) - dt) >= timedelta(hours=6)
        if stale:
            await refresh_practice_queue()
    except Exception:
        pass

    while True:
        wait_sec = _seconds_until_next_practice_check()
        await asyncio.sleep(wait_sec)
        try:
            await run_fresh_sync(source="local")
        except Exception:
            pass
        try:
            await refresh_practice_queue()
        except Exception:
            pass


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(background_refresher())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(title="Contest Tracker", lifespan=lifespan)
if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class AdminLoginRequest(BaseModel):
    pin: str


class ToggleRequest(BaseModel):
    platform_id: str
    enabled: bool


class CustomPlatformRequest(BaseModel):
    name: str
    type: str = "json"
    url: str
    color: str = "#06b6d4"
    base_url: str = ""
    items_path: str = ""
    title_field: str = "title"
    start_field: str = "start_time"
    duration_field: str = ""
    url_field: str = "url"
    row_selector: str = "tr"
    title_selector: str = "a"
    time_selector: str = "time"
    link_selector: str = ""


class PracticeStatusRequest(BaseModel):
    problem_id: str
    status: str | None = None
    notes: str | None = None


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/contests")
async def get_contests(response: Response):
    # 6-hour CDN edge cache (21600s) + 1h stale-while-revalidate for shared classmate traffic
    response.headers["Cache-Control"] = "public, s-maxage=21600, stale-while-revalidate=3600"
    cached = read_cached_contests()
    if is_stale(cached, hours=6):
        return await run_fresh_sync(source="cloud" if IS_VERCEL else "local")
    return cached


@app.post("/api/sync")
@app.get("/api/cron")
async def trigger_sync(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return await run_fresh_sync(source="cloud" if IS_VERCEL else "local")


@app.get("/api/platforms")
async def get_platforms():
    return load_runtime_platforms()


@app.post("/api/admin/login")
async def admin_login(req: AdminLoginRequest):
    configured_pin = get_admin_pin()
    if not configured_pin:
        raise HTTPException(status_code=503, detail="Admin PIN is not configured on this server.")
    if not hmac.compare_digest(req.pin.strip(), configured_pin):
        raise HTTPException(status_code=401, detail="Incorrect Admin PIN.")
    return {"ok": True, "token": sign_admin_token(), "expires_in": TOKEN_TTL_SEC}


@app.get("/api/admin/verify", dependencies=[Depends(require_admin)])
async def admin_verify():
    return {"ok": True}


@app.post("/api/platforms/toggle", dependencies=[Depends(require_admin)])
async def toggle_platform(req: ToggleRequest):
    platforms = load_runtime_platforms()
    if req.platform_id in platforms.get("builtin", {}):
        platforms["builtin"][req.platform_id]["enabled"] = req.enabled
        save_runtime_platforms(platforms)
        return {"ok": True}
    for custom in platforms.get("custom", []):
        if custom["id"] == req.platform_id:
            custom["enabled"] = req.enabled
            save_runtime_platforms(platforms)
            return {"ok": True}
    raise HTTPException(status_code=404, detail="Platform not found")


@app.post("/api/platforms/test", dependencies=[Depends(require_admin)])
async def test_custom_platform(req: CustomPlatformRequest):
    cfg = req.model_dump()
    cfg["id"] = "preview"
    try:
        async with httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=15.0, follow_redirects=True) as client:
            contests = await fetch_custom_platform(client, cfg)
        return {"ok": True, "count": len(contests), "sample": contests[:5]}
    except Exception as exc:
        return {"ok": False, "count": 0, "error": str(exc), "sample": []}


@app.post("/api/platforms/custom", dependencies=[Depends(require_admin)])
async def add_custom_platform(req: CustomPlatformRequest):
    platforms = load_runtime_platforms()
    slug = re.sub(r"[^a-z0-9]+", "-", req.name.lower()).strip("-") or "custom"
    existing_ids = {c["id"] for c in platforms.get("custom", [])} | set(platforms.get("builtin", {}).keys())
    pid = slug
    idx = 2
    while pid in existing_ids:
        pid = f"{slug}-{idx}"
        idx += 1

    entry = req.model_dump()
    entry["id"] = pid
    entry["enabled"] = True
    platforms.setdefault("custom", []).append(entry)
    save_runtime_platforms(platforms)
    return {"ok": True, "platform": entry}


@app.delete("/api/platforms/custom/{pid}", dependencies=[Depends(require_admin)])
async def delete_custom_platform(pid: str):
    platforms = load_runtime_platforms()
    before = len(platforms.get("custom", []))
    platforms["custom"] = [c for c in platforms.get("custom", []) if c["id"] != pid]
    if len(platforms["custom"]) == before:
        raise HTTPException(status_code=404, detail="Custom platform not found")
    save_runtime_platforms(platforms)
    return {"ok": True}


@app.get("/api/practice")
async def get_practice():
    dash = get_practice_dashboard()
    if dash["active_count"] == 0 and not dash["sync_status"]:
        return await refresh_practice_queue()
    return dash


@app.post("/api/practice/refresh")
async def refresh_practice():
    return await refresh_practice_queue()


@app.post("/api/practice/status")
async def update_practice_status(req: PracticeStatusRequest):
    if req.status and req.status not in ("not_started", "in_progress", "solved", "skipped"):
        raise HTTPException(status_code=400, detail="Invalid status value")
    try:
        dash = update_problem_status_tx(req.problem_id, status=req.status, notes=req.notes)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    # If candidate pool exhausted after solve/skip, expand into older contests to replenish
    if req.status in ("solved", "skipped") and dash["active_count"] < dash["max_active"] and dash["waitlist_count"] == 0:
        try:
            dash = await refresh_practice_queue(contest_limit=10, contest_offset=10)
        except Exception:
            pass
    return dash


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8765, reload=False)
