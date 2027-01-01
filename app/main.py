from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.auth.routes import router as auth_router
from app.auth.security import record_audit, require_role
from app.cg.native import native_cg_manager
from app.cg.routes import router as cg_router
from app.config import get_settings
from app.db.auto_backup import (
    auto_backup_manager,
    check_db_integrity,
    recover_stuck_playback_on_boot,
)
from app.db.database import db_session, get_db, get_setting, init_engine, seed_defaults, set_setting
from app.db.models import User
from app.destinations.routes import router as dest_router
from app.engine.compositor import compositor
from app.engine.fanout import fanout_manager
from app.engine.mediamtx_client import mediamtx_supervisor, router as mtx_router
from app.engine.state import state_hub
from app.engine.watchdog import watchdog
from app.live.routes import router as live_router
from app.mam.routes import router as mam_router
from app.relay.routes import router as relay_router
from app.scheduler.engine import scheduler
from app.scheduler.routes import router as sched_router
from app.ui.routes import router as ui_router


@asynccontextmanager
async def lifespan(_app: FastAPI):
    settings = get_settings()
    settings.ensure_dirs()
    init_engine()

    # Auto-heal corrupted SQLite DB from crash before seeding/starting playout
    db_file = Path(settings.db_path)
    if db_file.exists() and not check_db_integrity():
        corrupt_copy = db_file.with_suffix(f".corrupt.{int(asyncio.get_event_loop().time())}")
        db_file.rename(corrupt_copy)
        print(f"[AutoRecovery] SQLite integrity failed; moved to {corrupt_copy.name} and rebuilding.")
        init_engine()

    with db_session() as db:
        seed_defaults(db)

    # Restore full state automatically if DB was wiped/rebuilt, then resume interrupted items
    auto_backup_manager.try_restore_if_empty()
    recover_stuck_playback_on_boot()

    state_hub.bind_loop(asyncio.get_running_loop())
    native_cg_manager.sync_from_db()

    if settings.auto_start_playout:
        auto_backup_manager.start(interval_sec=30.0)
        mediamtx_supervisor.start(auto_download=True)
        native_cg_manager.start_clock_updater()
        compositor.start()
        scheduler.start()
        fanout_manager.start()
        watchdog.start()
    yield

    watchdog.stop()
    fanout_manager.stop()
    scheduler.stop()
    compositor.stop()
    native_cg_manager.stop_clock_updater()
    mediamtx_supervisor.stop()
    auto_backup_manager.stop()


app = FastAPI(title="247stream Broadcast Playout", version="2.0.0", lifespan=lifespan)

static_dir = Path(__file__).parent / "ui" / "static"
static_dir.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

# Include API & UI routers
app.include_router(auth_router)
app.include_router(mam_router)
app.include_router(cg_router)
app.include_router(sched_router)
app.include_router(live_router)
app.include_router(relay_router)
app.include_router(dest_router)
app.include_router(mtx_router)
app.include_router(ui_router)


@app.get("/healthz")
def healthz():
    return JSONResponse({"status": "ok", "on_air_state": state_hub.snapshot.on_air_state})


@app.get("/ping.js")
def ping_js():
    return FileResponse(static_dir / "ping.js", media_type="application/javascript") if (static_dir / "ping.js").exists() else JSONResponse({"ok": True})


@app.get("/favicon.ico")
def favicon():
    from fastapi.responses import Response
    svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><rect width="32" height="32" rx="8" fill="#0f172a"/><circle cx="16" cy="16" r="8" fill="#ef4444"/></svg>'
    return Response(content=svg, media_type="image/svg+xml")


@app.get("/api/system/state")
def get_system_state(_: User = Depends(require_role("viewer"))):
    return state_hub.to_dict()


@app.get("/api/system/settings")
def read_settings(_: User = Depends(require_role("viewer")), db: Session = Depends(get_db)):
    keys = [
        "channel_name", "timezone", "master_width", "master_height", "master_fps",
        "master_video_bitrate", "master_audio_bitrate", "x264_preset", "x264_threads",
        "master_mode", "cg_backend", "disk_quota_gb", "loop_rundown",
        "fallback_asset_id", "fallback_mode", "testcard_tone",
        "testcard_title", "testcard_subtitle", "testcard_badge",
        "slate_title", "slate_subtitle",
    ]
    return {k: get_setting(db, k) for k in keys}


class UpdateSettingsRequest(BaseModel):
    settings: dict
    restart_compositor: bool = False


@app.patch("/api/system/settings")
def update_settings(
    payload: UpdateSettingsRequest,
    user: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    allowed = {
        "channel_name", "timezone", "master_width", "master_height", "master_fps",
        "master_video_bitrate", "master_audio_bitrate", "x264_preset", "x264_threads",
        "master_mode", "cg_backend", "disk_quota_gb", "loop_rundown",
        "fallback_asset_id", "fallback_mode", "testcard_tone",
        "testcard_title", "testcard_subtitle", "testcard_badge",
        "slate_title", "slate_subtitle",
    }
    for k, v in payload.settings.items():
        if k in allowed:
            set_setting(db, k, v)
    db.commit()
    record_audit(db, user, "settings_update", ",".join(k for k in payload.settings if k in allowed))
    native_cg_manager.sync_from_db()
    if payload.restart_compositor:
        compositor.restart()
        if state_hub.snapshot.on_air_state == "SLATE_FILLER":
            from app.engine.switcher import switcher
            switcher.abort_current()
    return {"ok": True}


@app.post("/api/system/emergency-profile")
def emergency_profile(
    mode: str = "720p25",
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    """One-click CPU relief switch for Altare 125% CPU spikes."""
    if mode == "720p25":
        set_setting(db, "master_width", 1280)
        set_setting(db, "master_height", 720)
        set_setting(db, "master_fps", 25)
        set_setting(db, "master_video_bitrate", "2500k")
        set_setting(db, "master_mode", "compositor")
    elif mode == "1080p25":
        set_setting(db, "master_width", 1920)
        set_setting(db, "master_height", 1080)
        set_setting(db, "master_fps", 25)
        set_setting(db, "master_video_bitrate", "4000k")
        set_setting(db, "master_mode", "compositor")
    elif mode == "passthrough":
        set_setting(db, "master_mode", "passthrough")
    else:
        raise HTTPException(status_code=400, detail="Chế độ không hợp lệ")
    db.commit()
    compositor.restart()
    record_audit(db, user, "emergency_profile", mode)
    return {"ok": True, "mode": mode}


@app.post("/api/system/compositor/restart")
def restart_compositor(user: User = Depends(require_role("operator")), db: Session = Depends(get_db)):
    compositor.restart()
    record_audit(db, user, "compositor_restart")
    return {"ok": True}


@app.get("/api/backup/auto-status")
def auto_backup_status(_: User = Depends(require_role("viewer"))):
    snap = get_settings().backups_dir / "auto_snapshot.json"
    return {
        "exists": snap.exists(),
        "size_bytes": snap.stat().st_size if snap.exists() else 0,
        "last_saved_at": auto_backup_manager.last_saved_at,
    }


@app.post("/api/backup/auto-save")
def trigger_auto_backup(user: User = Depends(require_role("operator")), db: Session = Depends(get_db)):
    auto_backup_manager.save_now(force=True)
    record_audit(db, user, "auto_backup_save")
    return {"ok": True, "last_saved_at": auto_backup_manager.last_saved_at}


@app.get("/hls/{filename:path}")
def serve_hls(filename: str, _: User = Depends(require_role("viewer"))):
    settings = get_settings()
    target = (settings.hls_dir / filename).resolve()
    if not str(target).startswith(str(settings.hls_dir.resolve())) or not target.exists():
        raise HTTPException(status_code=404, detail="HLS segment not ready")
    media_type = "application/vnd.apple.mpegurl" if filename.endswith(".m3u8") else "video/mp2t"
    return FileResponse(target, media_type=media_type, headers={"Cache-Control": "no-store"})


@app.websocket("/ws/telemetry")
async def ws_telemetry(ws: WebSocket):
    await ws.accept()
    q = state_hub.subscribe()
    try:
        await ws.send_json({"type": "state", "data": state_hub.to_dict()})
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=2.5)
                await ws.send_json(msg)
            except asyncio.TimeoutError:
                await ws.send_json({"type": "state", "data": state_hub.to_dict()})
    except WebSocketDisconnect:
        pass
    finally:
        state_hub.unsubscribe(q)
