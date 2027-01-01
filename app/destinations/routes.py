from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import encrypt_secret, record_audit, require_role
from app.db.database import get_db
from app.db.models import Destination, User
from app.engine.fanout import fanout_manager

router = APIRouter(prefix="/api/destinations", tags=["destinations"])

PLATFORM_DEFAULTS = {
    "youtube": ("rtmps", "rtmps://a.rtmp.youtube.com/live2"),
    "facebook": ("rtmps", "rtmps://live-api-s.facebook.com:443/rtmp"),
    "twitch": ("rtmp", "rtmp://live.twitch.tv/app"),
    "rtmp": ("rtmp", ""),
    "srt": ("srt", ""),
}


def _serialize(d: Destination) -> dict:
    return {
        "id": d.id,
        "name": d.name,
        "platform": d.platform,
        "protocol": d.protocol,
        "url": d.url,
        "has_stream_key": bool(d.stream_key_enc),
        "scte35_enabled": d.scte35_enabled,
        "enabled": d.enabled,
        "status": d.status,
        "reconnect_count": d.reconnect_count,
        "last_error": d.last_error,
        "bitrate_kbps": d.bitrate_kbps,
        "fps": d.fps,
        "uptime_sec": d.uptime_sec,
    }


class DestCreateRequest(BaseModel):
    name: str
    platform: str = "youtube"
    protocol: str | None = None
    url: str = ""
    stream_key: str = ""
    scte35_enabled: bool = False
    enabled: bool = True


class DestUpdateRequest(BaseModel):
    name: str | None = None
    url: str | None = None
    stream_key: str | None = None
    scte35_enabled: bool | None = None
    enabled: bool | None = None


@router.get("")
def list_destinations(_: User = Depends(require_role("viewer")), db: Session = Depends(get_db)):
    rows = db.execute(select(Destination).order_by(Destination.id)).scalars().all()
    return [_serialize(r) for r in rows]


@router.post("")
def create_destination(
    payload: DestCreateRequest,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    default_proto, default_url = PLATFORM_DEFAULTS.get(payload.platform, ("rtmp", ""))
    protocol = payload.protocol or default_proto
    url = payload.url.strip() or default_url
    if not url.startswith(("rtmp://", "rtmps://", "srt://")):
        raise HTTPException(status_code=400, detail="URL đích phải bắt đầu bằng rtmp://, rtmps:// hoặc srt://")

    dest = Destination(
        name=payload.name.strip(),
        platform=payload.platform,
        protocol=protocol,
        url=url,
        stream_key_enc=encrypt_secret(payload.stream_key.strip()),
        scte35_enabled=payload.scte35_enabled and protocol == "srt",
        enabled=payload.enabled,
        status="stopped",
    )
    db.add(dest)
    db.flush()
    record_audit(db, user, "dest_create", f"id={dest.id} name={dest.name} platform={dest.platform}")
    return _serialize(dest)


@router.patch("/{dest_id}")
def update_destination(
    dest_id: int,
    payload: DestUpdateRequest,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    dest = db.get(Destination, dest_id)
    if not dest:
        raise HTTPException(status_code=404, detail="Không tìm thấy đích phát")
    if payload.name is not None:
        dest.name = payload.name.strip()
    if payload.url is not None:
        dest.url = payload.url.strip()
    if payload.stream_key is not None and payload.stream_key != "":
        dest.stream_key_enc = encrypt_secret(payload.stream_key.strip())
    if payload.scte35_enabled is not None:
        dest.scte35_enabled = payload.scte35_enabled and dest.protocol == "srt"
    if payload.enabled is not None:
        dest.enabled = payload.enabled
    db.flush()
    record_audit(db, user, "dest_update", f"id={dest.id} enabled={dest.enabled}")
    return _serialize(dest)


@router.post("/{dest_id}/toggle")
def toggle_destination(
    dest_id: int,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    dest = db.get(Destination, dest_id)
    if not dest:
        raise HTTPException(status_code=404, detail="Không tìm thấy đích phát")
    dest.enabled = not dest.enabled
    db.flush()
    record_audit(db, user, "dest_toggle", f"id={dest.id} enabled={dest.enabled}")
    return _serialize(dest)


@router.post("/{dest_id}/reconnect")
def reconnect_destination(
    dest_id: int,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    dest = db.get(Destination, dest_id)
    if not dest:
        raise HTTPException(status_code=404, detail="Không tìm thấy đích phát")
    fanout_manager.restart_destination(dest_id)
    record_audit(db, user, "dest_reconnect", f"id={dest.id}")
    return {"ok": True}


@router.delete("/{dest_id}")
def delete_destination(
    dest_id: int,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    dest = db.get(Destination, dest_id)
    if not dest:
        raise HTTPException(status_code=404, detail="Không tìm thấy đích phát")
    db.delete(dest)
    record_audit(db, user, "dest_delete", f"id={dest_id}")
    return {"ok": True}
