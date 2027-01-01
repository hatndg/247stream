from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import record_audit, require_role
from app.db.database import get_db
from app.db.models import AdBlock, AdBlockItem, AsRunLog, MediaAsset, RundownItem, User
from app.engine.state import state_hub
from app.engine.switcher import switcher

router = APIRouter(prefix="/api", tags=["scheduler"])


def _serialize_item(r: RundownItem) -> dict:
    return {
        "id": r.id,
        "position": r.position,
        "title": r.title or (r.asset.title if r.asset else (r.ad_block.name if r.ad_block else (r.live_slot.name if r.live_slot else (r.relay_source.name if r.relay_source else "")))),
        "item_type": r.item_type,
        "asset_id": r.asset_id,
        "ad_block_id": r.ad_block_id,
        "live_slot_id": r.live_slot_id,
        "cg_template_id": r.cg_template_id,
        "relay_source_id": r.relay_source_id,
        "start_mode": r.start_mode,
        "scheduled_at": r.scheduled_at.isoformat() if r.scheduled_at else None,
        "planned_duration_ms": r.planned_duration_ms or (r.asset.effective_duration_ms if r.asset else (r.ad_block.target_duration_ms if r.ad_block else 0)),
        "status": r.status,
        "played_at": r.played_at.isoformat() if r.played_at else None,
    }


class RundownCreateRequest(BaseModel):
    title: str = ""
    item_type: str = "media"
    asset_id: int | None = None
    ad_block_id: int | None = None
    live_slot_id: int | None = None
    cg_template_id: int | None = None
    relay_source_id: int | None = None
    start_mode: str = "sequential"
    scheduled_at: str | None = None
    planned_duration_ms: int = 0
    payload: dict[str, Any] = {}


class ReorderRequest(BaseModel):
    ordered_ids: list[int]


class AdBlockCreateRequest(BaseModel):
    name: str
    target_duration_ms: int = 120000
    scte35_splice_id: int = 1
    auto_fill_filler: bool = True
    asset_ids: list[int] = []


@router.get("/rundown")
def list_rundown(_: User = Depends(require_role("viewer")), db: Session = Depends(get_db)):
    rows = db.execute(select(RundownItem).order_by(RundownItem.position, RundownItem.id)).scalars().all()
    return {"items": [_serialize_item(r) for r in rows]}


@router.post("/rundown")
def add_rundown_item(
    payload: RundownCreateRequest,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    existing = db.execute(select(RundownItem.position).order_by(RundownItem.position.desc()).limit(1)).scalar_one_or_none()
    next_pos = (existing + 1) if existing is not None else 0
    sched_dt = None
    if payload.scheduled_at:
        try:
            sched_dt = datetime.fromisoformat(payload.scheduled_at.replace("Z", "+00:00"))
        except ValueError:
            raise HTTPException(status_code=400, detail="Định dạng thời gian scheduled_at không hợp lệ")

    item = RundownItem(
        position=next_pos,
        title=payload.title.strip(),
        item_type=payload.item_type,
        asset_id=payload.asset_id,
        ad_block_id=payload.ad_block_id,
        live_slot_id=payload.live_slot_id,
        cg_template_id=payload.cg_template_id,
        relay_source_id=payload.relay_source_id,
        start_mode=payload.start_mode,
        scheduled_at=sched_dt,
        planned_duration_ms=payload.planned_duration_ms,
        payload_json=json.dumps(payload.payload, ensure_ascii=False),
        status="queued",
    )
    db.add(item)
    db.flush()
    record_audit(db, user, "rundown_add", f"id={item.id} type={item.item_type}")
    db.commit()
    db.refresh(item)
    if state_hub.snapshot.on_air_state == "SLATE_FILLER":
        switcher.abort_current()
    return _serialize_item(item)


@router.post("/rundown/reorder")
def reorder_rundown(
    payload: ReorderRequest,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    for pos, item_id in enumerate(payload.ordered_ids):
        row = db.get(RundownItem, item_id)
        if row:
            row.position = pos
    record_audit(db, user, "rundown_reorder", f"count={len(payload.ordered_ids)}")
    return {"ok": True}


@router.post("/rundown/skip")
def skip_current(user: User = Depends(require_role("operator")), db: Session = Depends(get_db)):
    state_hub.request_skip_current()
    switcher.abort_current()
    record_audit(db, user, "playout_skip")
    return {"ok": True}


@router.post("/rundown/reset")
def reset_rundown(user: User = Depends(require_role("operator")), db: Session = Depends(get_db)):
    rows = db.execute(select(RundownItem)).scalars().all()
    for r in rows:
        r.status = "queued"
    record_audit(db, user, "rundown_reset")
    db.commit()
    if state_hub.snapshot.on_air_state == "SLATE_FILLER":
        switcher.abort_current()
    return {"ok": True}


@router.delete("/rundown/{item_id}")
def delete_rundown_item(
    item_id: int,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    row = db.get(RundownItem, item_id)
    if not row:
        raise HTTPException(status_code=404, detail="Không tìm thấy item trong lịch phát")
    db.delete(row)
    record_audit(db, user, "rundown_delete", f"id={item_id}")
    return {"ok": True}


@router.get("/ad-blocks")
def list_ad_blocks(_: User = Depends(require_role("viewer")), db: Session = Depends(get_db)):
    blocks = db.execute(select(AdBlock).order_by(AdBlock.id.desc())).scalars().all()
    return [
        {
            "id": b.id,
            "name": b.name,
            "target_duration_ms": b.target_duration_ms,
            "scte35_splice_id": b.scte35_splice_id,
            "auto_fill_filler": b.auto_fill_filler,
            "items": [
                {"id": it.id, "asset_id": it.asset_id, "title": it.asset.title if it.asset else "", "duration_ms": it.asset.effective_duration_ms if it.asset else 0}
                for it in b.items
            ],
        }
        for b in blocks
    ]


@router.post("/ad-blocks")
def create_ad_block(
    payload: AdBlockCreateRequest,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    block = AdBlock(
        name=payload.name.strip(),
        target_duration_ms=payload.target_duration_ms,
        scte35_splice_id=payload.scte35_splice_id,
        auto_fill_filler=payload.auto_fill_filler,
    )
    db.add(block)
    db.flush()
    for pos, aid in enumerate(payload.asset_ids):
        if db.get(MediaAsset, aid):
            db.add(AdBlockItem(ad_block_id=block.id, asset_id=aid, position=pos))
    record_audit(db, user, "ad_block_create", f"id={block.id} name={block.name}")
    return {"id": block.id, "name": block.name}


@router.delete("/ad-blocks/{block_id}")
def delete_ad_block(
    block_id: int,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    block = db.get(AdBlock, block_id)
    if not block:
        raise HTTPException(status_code=404, detail="Không tìm thấy Ad Block")
    db.delete(block)
    record_audit(db, user, "ad_block_delete", f"id={block_id}")
    return {"ok": True}


@router.get("/as-run")
def list_as_run(limit: int = 100, _: User = Depends(require_role("viewer")), db: Session = Depends(get_db)):
    rows = db.execute(select(AsRunLog).order_by(AsRunLog.id.desc()).limit(min(limit, 500))).scalars().all()
    return [
        {
            "id": r.id,
            "event_type": r.event_type,
            "title": r.title,
            "source_ref": r.source_ref,
            "started_at": r.started_at.isoformat(),
            "ended_at": r.ended_at.isoformat() if r.ended_at else None,
            "duration_ms": r.duration_ms,
            "scte35_id": r.scte35_id,
            "reason": r.reason,
        }
        for r in rows
    ]
