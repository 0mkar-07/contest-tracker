"""Lightweight FastAPI backend for the personal Contest Tracker app."""

from __future__ import annotations

import asyncio
import json
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from fetchers import DEFAULT_HEADERS, fetch_custom_platform
from sync import CONTESTS_FILE, DATA_DIR, PLATFORMS_FILE, load_platforms, sync_all

ROOT = Path(__file__).resolve().parent
CONFIG_FILE = ROOT / "config.json"
STATIC_DIR = ROOT / "static"


def load_config() -> dict[str, Any]:
    if not CONFIG_FILE.exists():
        return {"cloud_feed_url": "", "auto_sync_hours": 6}
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def save_config(cfg: dict[str, Any]) -> None:
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def save_platforms(data: dict[str, Any]) -> None:
    PLATFORMS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")


def read_cached_contests() -> dict[str, Any] | None:
    if not CONTESTS_FILE.exists():
        return None
    try:
        return json.loads(CONTESTS_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


async def pull_cloud_feed(cloud_url: str) -> dict[str, Any]:
    async with httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(cloud_url)
        resp.raise_for_status()
        data = resp.json()
    if "contests" not in data:
        raise ValueError("Cloud feed JSON missing 'contests' list")
    data["source"] = "cloud"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    CONTESTS_FILE.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data


def is_stale(data: dict[str, Any] | None, hours: int = 6) -> bool:
    if not data or not data.get("synced_at_utc"):
        return True
    try:
        synced = datetime.fromisoformat(data["synced_at_utc"].replace("Z", "+00:00"))
        return datetime.now(timezone.utc) - synced >= timedelta(hours=hours)
    except Exception:
        return True


async def background_refresher() -> None:
    """Refresh every N hours while the local app is running."""
    while True:
        cfg = load_config()
        hours = max(int(cfg.get("auto_sync_hours", 6)), 1)
        await asyncio.sleep(hours * 3600)
        try:
            cloud_url = (cfg.get("cloud_feed_url") or "").strip()
            if cloud_url:
                cloud_data = await pull_cloud_feed(cloud_url)
                if not is_stale(cloud_data, hours):
                    continue
            await sync_all(source="local")
        except Exception:
            try:
                await sync_all(source="local")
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
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


class ToggleRequest(BaseModel):
    platform_id: str
    enabled: bool


class CustomPlatformRequest(BaseModel):
    name: str
    type: str = "json"  # json | html | rss | ics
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


class SyncRequest(BaseModel):
    mode: str = "auto"  # auto | cloud | local


class ConfigRequest(BaseModel):
    cloud_feed_url: str = ""
    auto_sync_hours: int = 6


@app.get("/")
async def index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/contests")
async def get_contests():
    cfg = load_config()
    cached = read_cached_contests()
    hours = max(int(cfg.get("auto_sync_hours", 6)), 1)
    cloud_url = (cfg.get("cloud_feed_url") or "").strip()

    if is_stale(cached, hours):
        if cloud_url:
            try:
                cloud_data = await pull_cloud_feed(cloud_url)
                if not is_stale(cloud_data, hours):
                    return cloud_data
            except Exception:
                pass
        return await sync_all(source="local")
    return cached


@app.post("/api/sync")
async def trigger_sync(req: SyncRequest):
    cfg = load_config()
    cloud_url = (cfg.get("cloud_feed_url") or "").strip()

    if req.mode == "cloud":
        if not cloud_url:
            raise HTTPException(status_code=400, detail="Cloud Feed URL is not configured yet.")
        try:
            return await pull_cloud_feed(cloud_url)
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Cloud fetch failed: {exc}") from exc

    return await sync_all(source="local")


@app.get("/api/platforms")
async def get_platforms():
    return load_platforms()


@app.post("/api/platforms/toggle")
async def toggle_platform(req: ToggleRequest):
    platforms = load_platforms()
    if req.platform_id in platforms.get("builtin", {}):
        platforms["builtin"][req.platform_id]["enabled"] = req.enabled
        save_platforms(platforms)
        return {"ok": True}
    for custom in platforms.get("custom", []):
        if custom["id"] == req.platform_id:
            custom["enabled"] = req.enabled
            save_platforms(platforms)
            return {"ok": True}
    raise HTTPException(status_code=404, detail="Platform not found")


@app.post("/api/platforms/test")
async def test_custom_platform(req: CustomPlatformRequest):
    cfg = req.model_dump()
    cfg["id"] = "preview"
    try:
        async with httpx.AsyncClient(headers=DEFAULT_HEADERS, timeout=15.0, follow_redirects=True) as client:
            contests = await fetch_custom_platform(client, cfg)
        return {"ok": True, "count": len(contests), "sample": contests[:5]}
    except Exception as exc:
        return {"ok": False, "count": 0, "error": str(exc), "sample": []}


@app.post("/api/platforms/custom")
async def add_custom_platform(req: CustomPlatformRequest):
    platforms = load_platforms()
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
    save_platforms(platforms)
    return {"ok": True, "platform": entry}


@app.delete("/api/platforms/custom/{pid}")
async def delete_custom_platform(pid: str):
    platforms = load_platforms()
    before = len(platforms.get("custom", []))
    platforms["custom"] = [c for c in platforms.get("custom", []) if c["id"] != pid]
    if len(platforms["custom"]) == before:
        raise HTTPException(status_code=404, detail="Custom platform not found")
    save_platforms(platforms)
    return {"ok": True}


@app.get("/api/config")
async def get_config():
    return load_config()


@app.post("/api/config")
async def update_config(req: ConfigRequest):
    cfg = {"cloud_feed_url": req.cloud_feed_url.strip(), "auto_sync_hours": max(1, req.auto_sync_hours)}
    save_config(cfg)
    return {"ok": True, "config": cfg}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("app:app", host="127.0.0.1", port=8765, reload=False)
