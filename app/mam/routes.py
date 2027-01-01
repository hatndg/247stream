from __future__ import annotations

import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import record_audit, require_role
from app.config import get_settings
from app.db.database import db_session, get_db
from app.db.models import MediaAsset, User
from app.mam.gdrive import download_gdrive_file, enforce_disk_quota, extract_gdrive_file_id, get_dir_size_bytes
from app.mam.normalizer import normalize_asset
from app.mam.scanner import probe_media

router = APIRouter(prefix="/api/mam", tags=["mam"])

_SAFE_NAME = re.compile(r"[^a-zA-Z0-9._-]+")


def _safe_filename(name: str) -> str:
    base = os.path.basename(name or "video.mp4")
    cleaned = _SAFE_NAME.sub("_", base).strip("._")
    return cleaned or "video.mp4"


def _serialize_asset(a: MediaAsset) -> dict:
    return {
        "id": a.id,
        "title": a.title,
        "source_type": a.source_type,
        "source_ref": a.source_ref,
        "local_path": a.local_path,
        "normalized_path": a.normalized_path,
        "category": a.category,
        "duration_ms": a.duration_ms,
        "effective_duration_ms": a.effective_duration_ms,
        "width": a.width,
        "height": a.height,
        "fps": a.fps,
        "codec_v": a.codec_v,
        "codec_a": a.codec_a,
        "in_ms": a.in_ms,
        "out_ms": a.out_ms,
        "file_size": a.file_size,
        "status": a.status,
        "error_message": a.error_message,
        "last_used_at": a.last_used_at.isoformat() if a.last_used_at else None,
        "created_at": a.created_at.isoformat() if a.created_at else None,
    }


def _bg_download_gdrive(asset_id: int, url_or_id: str, auto_normalize: bool) -> None:
    settings = get_settings()
    fid = extract_gdrive_file_id(url_or_id) or f"asset_{asset_id}"
    dest = Path(settings.media_dir) / f"gdrive_{asset_id}_{fid[:12]}.mp4"
    try:
        download_gdrive_file(url_or_id, dest)
        info = probe_media(str(dest))
        with db_session() as db:
            asset = db.get(MediaAsset, asset_id)
            if asset:
                asset.local_path = str(dest)
                asset.duration_ms = info.duration_ms
                asset.width = info.width
                asset.height = info.height
                asset.fps = info.fps
                asset.codec_v = info.codec_v
                asset.codec_a = info.codec_a
                asset.file_size = info.file_size or dest.stat().st_size
                asset.status = "ready"
                asset.error_message = None
                asset.last_used_at = datetime.now(timezone.utc)
            enforce_disk_quota(db, protect_asset_id=asset_id)
        if auto_normalize:
            normalize_asset(asset_id)
    except Exception as exc:
        with db_session() as db:
            asset = db.get(MediaAsset, asset_id)
            if asset:
                asset.status = "error"
                asset.error_message = str(exc)[:400]


class UrlAssetRequest(BaseModel):
    title: str
    url: str
    category: str = "program"
    duration_ms: int = 0


class GDriveAssetRequest(BaseModel):
    title: str
    url_or_id: str
    category: str = "program"
    download_now: bool = True
    auto_normalize: bool = False


class UpdateAssetRequest(BaseModel):
    title: str | None = None
    category: str | None = None
    in_ms: int | None = None
    out_ms: int | None = None


@router.get("/assets")
def list_assets(
    category: str | None = None,
    _: User = Depends(require_role("viewer")),
    db: Session = Depends(get_db),
):
    stmt = select(MediaAsset).order_by(MediaAsset.id.desc())
    if category:
        stmt = stmt.where(MediaAsset.category == category)
    rows = db.execute(stmt).scalars().all()
    settings = get_settings()
    used_bytes = get_dir_size_bytes(Path(settings.media_dir)) + get_dir_size_bytes(settings.normalized_dir)
    return {
        "assets": [_serialize_asset(a) for a in rows],
        "disk": {
            "used_gb": round(used_bytes / (1024**3), 2),
            "quota_gb": settings.disk_quota_gb,
        },
    }


@router.post("/upload")
async def upload_asset(
    file: UploadFile = File(...),
    title: str = Form(""),
    category: str = Form("program"),
    auto_normalize: bool = Form(False),
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    settings = get_settings()
    safe_name = _safe_filename(file.filename or "upload.mp4")
    stamp = int(datetime.now(timezone.utc).timestamp() * 1000)
    dest = Path(settings.media_dir) / f"{stamp}_{safe_name}"
    dest.parent.mkdir(parents=True, exist_ok=True)

    size = 0
    with dest.open("wb") as out:
        while chunk := await file.read(1024 * 1024):
            out.write(chunk)
            size += len(chunk)

    asset = MediaAsset(
        title=title.strip() or safe_name,
        source_type="local",
        source_ref=safe_name,
        local_path=str(dest),
        category=category,
        file_size=size,
        status="ready",
    )
    try:
        info = probe_media(str(dest))
        asset.duration_ms = info.duration_ms
        asset.width = info.width
        asset.height = info.height
        asset.fps = info.fps
        asset.codec_v = info.codec_v
        asset.codec_a = info.codec_a
        asset.file_size = info.file_size or size
    except Exception as exc:
        asset.error_message = f"ffprobe warning: {exc}"

    db.add(asset)
    db.flush()
    enforce_disk_quota(db, protect_asset_id=asset.id)
    record_audit(db, user, "mam_upload", f"id={asset.id} title={asset.title}")
    asset_id = asset.id
    if auto_normalize:
        asset.status = "normalizing"
    db.commit()
    db.refresh(asset)

    if auto_normalize:
        threading.Thread(target=normalize_asset, args=(asset_id,), daemon=True).start()

    return _serialize_asset(asset)


@router.post("/url")
def add_url_asset(
    payload: UrlAssetRequest,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    if not payload.url.startswith(("http://", "https://", "rtmp://", "rtmps://", "rtsp://", "srt://")):
        raise HTTPException(status_code=400, detail="URL nguồn không hợp lệ")
    asset = MediaAsset(
        title=payload.title.strip(),
        source_type="url",
        source_ref=payload.url.strip(),
        category=payload.category,
        duration_ms=payload.duration_ms,
        status="ready",
    )
    db.add(asset)
    db.flush()
    record_audit(db, user, "mam_add_url", f"id={asset.id} url={asset.source_ref[:80]}")
    db.commit()
    db.refresh(asset)
    return _serialize_asset(asset)


@router.post("/gdrive")
def add_gdrive_asset(
    payload: GDriveAssetRequest,
    background_tasks: BackgroundTasks,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    fid = extract_gdrive_file_id(payload.url_or_id)
    if not fid:
        raise HTTPException(status_code=400, detail="Link hoặc File ID Google Drive không hợp lệ")
    asset = MediaAsset(
        title=payload.title.strip(),
        source_type="gdrive",
        source_ref=payload.url_or_id.strip(),
        category=payload.category,
        status="downloading" if payload.download_now else "missing",
    )
    db.add(asset)
    db.flush()
    record_audit(db, user, "mam_add_gdrive", f"id={asset.id} fid={fid}")
    asset_id = asset.id
    db.commit()
    db.refresh(asset)

    if payload.download_now:
        background_tasks.add_task(_bg_download_gdrive, asset_id, payload.url_or_id.strip(), payload.auto_normalize)
    return _serialize_asset(asset)


@router.post("/assets/{asset_id}/download")
def trigger_gdrive_download(
    asset_id: int,
    background_tasks: BackgroundTasks,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    asset = db.get(MediaAsset, asset_id)
    if not asset or asset.source_type != "gdrive":
        raise HTTPException(status_code=404, detail="Không tìm thấy asset Google Drive")
    asset.status = "downloading"
    source_ref = asset.source_ref
    record_audit(db, user, "mam_gdrive_download", f"id={asset.id}")
    db.commit()
    background_tasks.add_task(_bg_download_gdrive, asset_id, source_ref, False)
    return {"ok": True}


@router.post("/assets/{asset_id}/normalize")
def trigger_normalize(
    asset_id: int,
    background_tasks: BackgroundTasks,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    asset = db.get(MediaAsset, asset_id)
    if not asset or not asset.local_path:
        raise HTTPException(status_code=404, detail="Asset chưa có file cục bộ để chuẩn hóa")
    asset.status = "normalizing"
    record_audit(db, user, "mam_normalize", f"id={asset.id}")
    db.commit()
    background_tasks.add_task(normalize_asset, asset_id)
    return {"ok": True}


@router.patch("/assets/{asset_id}")
def update_asset(
    asset_id: int,
    payload: UpdateAssetRequest,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    asset = db.get(MediaAsset, asset_id)
    if not asset:
        raise HTTPException(status_code=404, detail="Không tìm thấy media")
    if payload.title is not None:
        asset.title = payload.title.strip()
    if payload.category is not None:
        asset.category = payload.category
    if payload.in_ms is not None:
        asset.in_ms = max(0, payload.in_ms)
    if payload.out_ms is not None:
        asset.out_ms = payload.out_ms if payload.out_ms > 0 else None
    record_audit(db, user, "mam_update", f"id={asset.id}")
    return _serialize_asset(asset)


@router.delete("/assets/{asset_id}")
def delete_asset(
    asset_id: int,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    asset = db.get(MediaAsset, asset_id)
    if not asset:
        raise HTTPException(status_code=404, detail="Không tìm thấy media")
    for p in (asset.local_path, asset.normalized_path):
        if p and os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass
    db.delete(asset)
    record_audit(db, user, "mam_delete", f"id={asset_id} title={asset.title}")
    return {"ok": True}
