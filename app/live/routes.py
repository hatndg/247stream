from __future__ import annotations

import re
import secrets

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import decrypt_secret, encrypt_secret, hash_password, record_audit, require_role
from app.config import get_settings
from app.db.database import get_db
from app.db.models import LiveSlot, User
from app.engine.state import state_hub
from app.engine.switcher import switcher

router = APIRouter(prefix="/api/live", tags=["live"])

_PATH_SLUG = re.compile(r"[^a-z0-9_-]+")


def _serialize(slot: LiveSlot, reveal_key: bool = False) -> dict:
    settings = get_settings()
    key = decrypt_secret(slot.stream_key_enc) if reveal_key else ""
    srt_pass = decrypt_secret(slot.srt_passphrase_enc) if reveal_key else ""
    return {
        "id": slot.id,
        "name": slot.name,
        "ingest_path": slot.ingest_path,
        "auto_on_connect": slot.auto_on_connect,
        "grace_timeout_sec": slot.grace_timeout_sec,
        "priority": slot.priority,
        "is_enabled": slot.is_enabled,
        "is_online": slot.is_online,
        "last_online_at": slot.last_online_at.isoformat() if slot.last_online_at else None,
        "rtmp_url": f"rtmp://<SERVER_HOST>:{settings.rtmp_port}/{slot.ingest_path}",
        "srt_url": f"srt://<SERVER_HOST>:{settings.srt_port}?streamid=publish:{slot.ingest_path}",
        "stream_key": key if reveal_key else "••••••••",
        "srt_passphrase": srt_pass if reveal_key else "",
    }


class LiveSlotCreateRequest(BaseModel):
    name: str
    slug: str = ""
    auto_on_connect: bool = False
    grace_timeout_sec: int = 3
    priority: int = 10


class LiveSlotUpdateRequest(BaseModel):
    name: str | None = None
    auto_on_connect: bool | None = None
    grace_timeout_sec: int | None = None
    is_enabled: bool | None = None


@router.get("/slots")
def list_slots(user: User = Depends(require_role("viewer")), db: Session = Depends(get_db)):
    reveal = user.role in ("admin", "operator")
    rows = db.execute(select(LiveSlot).order_by(LiveSlot.priority, LiveSlot.id)).scalars().all()
    return [_serialize(r, reveal_key=reveal) for r in rows]


@router.post("/slots")
def create_slot(
    payload: LiveSlotCreateRequest,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    raw_slug = payload.slug.strip().lower() or payload.name.strip().lower()
    slug = _PATH_SLUG.sub("-", raw_slug).strip("-") or f"cam-{secrets.token_hex(2)}"
    ingest_path = f"live/{slug}"
    if db.execute(select(LiveSlot).where(LiveSlot.ingest_path == ingest_path)).scalar_one_or_none():
        raise HTTPException(status_code=409, detail=f"Đường dẫn '{ingest_path}' đã tồn tại")

    stream_key = secrets.token_urlsafe(18)
    slot = LiveSlot(
        name=payload.name.strip(),
        ingest_path=ingest_path,
        stream_key_hash=hash_password(stream_key),
        stream_key_enc=encrypt_secret(stream_key),
        auto_on_connect=payload.auto_on_connect,
        grace_timeout_sec=max(1, payload.grace_timeout_sec),
        priority=payload.priority,
        is_enabled=True,
    )
    db.add(slot)
    db.flush()
    record_audit(db, user, "live_slot_create", f"path={ingest_path}")
    return _serialize(slot, reveal_key=True)


@router.patch("/slots/{slot_id}")
def update_slot(
    slot_id: int,
    payload: LiveSlotUpdateRequest,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    slot = db.get(LiveSlot, slot_id)
    if not slot:
        raise HTTPException(status_code=404, detail="Không tìm thấy Live Slot")
    if payload.name is not None:
        slot.name = payload.name.strip()
    if payload.auto_on_connect is not None:
        slot.auto_on_connect = payload.auto_on_connect
    if payload.grace_timeout_sec is not None:
        slot.grace_timeout_sec = max(1, payload.grace_timeout_sec)
    if payload.is_enabled is not None:
        slot.is_enabled = payload.is_enabled
    record_audit(db, user, "live_slot_update", f"id={slot.id}")
    return _serialize(slot, reveal_key=True)


@router.post("/slots/{slot_id}/rotate-key")
def rotate_key(
    slot_id: int,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    slot = db.get(LiveSlot, slot_id)
    if not slot:
        raise HTTPException(status_code=404, detail="Không tìm thấy Live Slot")
    new_key = secrets.token_urlsafe(18)
    slot.stream_key_hash = hash_password(new_key)
    slot.stream_key_enc = encrypt_secret(new_key)
    record_audit(db, user, "live_key_rotate", f"id={slot.id}")
    return _serialize(slot, reveal_key=True)


@router.post("/slots/{slot_id}/cut")
def cut_to_live(
    slot_id: int,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    slot = db.get(LiveSlot, slot_id)
    if not slot or not slot.is_enabled:
        raise HTTPException(status_code=404, detail="Live Slot không tồn tại hoặc đang tắt")
    state_hub.request_live_cut(slot.id, reason=f"manual:{user.username}")
    switcher.abort_current()
    record_audit(db, user, "live_cut", f"slot={slot.ingest_path}")
    return {"ok": True, "slot": slot.name}


@router.post("/return")
def return_to_auto(user: User = Depends(require_role("operator")), db: Session = Depends(get_db)):
    state_hub.request_return_to_auto()
    switcher.abort_current()
    record_audit(db, user, "live_return_auto")
    return {"ok": True}


@router.delete("/slots/{slot_id}")
def delete_slot(
    slot_id: int,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    slot = db.get(LiveSlot, slot_id)
    if not slot:
        raise HTTPException(status_code=404, detail="Không tìm thấy Live Slot")
    db.delete(slot)
    record_audit(db, user, "live_slot_delete", f"id={slot_id}")
    return {"ok": True}
