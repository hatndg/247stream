from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import record_audit, require_role
from app.db.database import get_db
from app.db.models import RelaySource, User
from app.engine.state import state_hub
from app.engine.switcher import switcher
from app.mam.scanner import probe_media

router = APIRouter(prefix="/api/relay", tags=["relay"])


def detect_protocol(url: str) -> str:
    low = (url or "").strip().lower()
    if low.startswith("rtsp://"):
        return "rtsp"
    if low.startswith("rtmps://"):
        return "rtmps"
    if low.startswith("rtmp://"):
        return "rtmp"
    if low.startswith("srt://"):
        return "srt"
    if ".m3u8" in low:
        return "hls"
    return "http"


def _serialize(r: RelaySource) -> dict:
    snap = state_hub.snapshot
    is_on_air = snap.on_air_state == "RELAY" and snap.current_relay_id == r.id
    return {
        "id": r.id,
        "name": r.name,
        "source_url": r.source_url,
        "protocol": r.protocol,
        "user_agent": r.user_agent,
        "referer": r.referer,
        "use_live_logo": r.use_live_logo,
        "auto_reconnect": r.auto_reconnect,
        "is_enabled": r.is_enabled,
        "is_on_air": is_on_air,
        "last_error": r.last_error,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


class RelayCreateRequest(BaseModel):
    name: str
    source_url: str
    user_agent: str = ""
    referer: str = ""
    use_live_logo: bool = True
    auto_reconnect: bool = True


class RelayUpdateRequest(BaseModel):
    name: str | None = None
    source_url: str | None = None
    user_agent: str | None = None
    referer: str | None = None
    use_live_logo: bool | None = None
    auto_reconnect: bool | None = None
    is_enabled: bool | None = None


def _validate_url(url: str) -> str:
    clean = (url or "").strip()
    if not clean.startswith(("http://", "https://", "rtsp://", "rtmp://", "rtmps://", "srt://")):
        raise HTTPException(
            status_code=400,
            detail="URL tiếp sóng phải bắt đầu bằng http://, https:// (.m3u8), rtsp://, rtmp://, rtmps:// hoặc srt://",
        )
    return clean


@router.get("/sources")
def list_relays(_: User = Depends(require_role("viewer")), db: Session = Depends(get_db)):
    rows = db.execute(select(RelaySource).order_by(RelaySource.id.desc())).scalars().all()
    return [_serialize(r) for r in rows]


@router.post("/sources")
def create_relay(
    payload: RelayCreateRequest,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    url = _validate_url(payload.source_url)
    row = RelaySource(
        name=payload.name.strip(),
        source_url=url,
        protocol=detect_protocol(url),
        user_agent=payload.user_agent.strip(),
        referer=payload.referer.strip(),
        use_live_logo=payload.use_live_logo,
        auto_reconnect=payload.auto_reconnect,
        is_enabled=True,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    record_audit(db, user, "relay_create", f"id={row.id} proto={row.protocol} name={row.name}")
    return _serialize(row)


@router.patch("/sources/{relay_id}")
def update_relay(
    relay_id: int,
    payload: RelayUpdateRequest,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    row = db.get(RelaySource, relay_id)
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy nguồn tiếp sóng")
    if payload.name is not None:
        row.name = payload.name.strip()
    if payload.source_url is not None:
        url = _validate_url(payload.source_url)
        row.source_url = url
        row.protocol = detect_protocol(url)
    if payload.user_agent is not None:
        row.user_agent = payload.user_agent.strip()
    if payload.referer is not None:
        row.referer = payload.referer.strip()
    if payload.use_live_logo is not None:
        row.use_live_logo = payload.use_live_logo
    if payload.auto_reconnect is not None:
        row.auto_reconnect = payload.auto_reconnect
    if payload.is_enabled is not None:
        row.is_enabled = payload.is_enabled
    db.commit()
    db.refresh(row)
    record_audit(db, user, "relay_update", f"id={row.id}")
    return _serialize(row)


@router.post("/sources/{relay_id}/probe")
def probe_relay(
    relay_id: int,
    _: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    row = db.get(RelaySource, relay_id)
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy nguồn tiếp sóng")
    try:
        info = probe_media(row.source_url, timeout=12)
        row.last_error = None
        db.commit()
        return {
            "ok": True,
            "width": info.width,
            "height": info.height,
            "fps": info.fps,
            "codec_v": info.codec_v,
            "codec_a": info.codec_a,
        }
    except Exception as exc:
        row.last_error = str(exc)[:300]
        db.commit()
        raise HTTPException(status_code=502, detail=f"Không đọc được luồng: {row.last_error}")


@router.post("/sources/{relay_id}/air")
def start_relay_on_air(
    relay_id: int,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    row = db.get(RelaySource, relay_id)
    if not row or not row.is_enabled:
        raise HTTPException(status_code=404, detail="Nguồn tiếp sóng không tồn tại hoặc đang tắt")
    state_hub.request_relay_cut(row.id, reason=f"manual:{user.username}")
    switcher.abort_current()
    record_audit(db, user, "relay_air", f"id={row.id} name={row.name}")
    return {"ok": True, "name": row.name}


@router.post("/stop")
def stop_relay(user: User = Depends(require_role("operator")), db: Session = Depends(get_db)):
    state_hub.request_return_to_auto()
    switcher.abort_current()
    record_audit(db, user, "relay_stop")
    return {"ok": True}


@router.delete("/sources/{relay_id}")
def delete_relay(
    relay_id: int,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    row = db.get(RelaySource, relay_id)
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy nguồn tiếp sóng")
    if state_hub.snapshot.on_air_state == "RELAY" and state_hub.snapshot.current_relay_id == relay_id:
        state_hub.request_return_to_auto()
        switcher.abort_current()
    db.delete(row)
    db.commit()
    record_audit(db, user, "relay_delete", f"id={relay_id}")
    return {"ok": True}
