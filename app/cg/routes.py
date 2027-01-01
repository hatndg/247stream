from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import record_audit, require_role
from app.cg.html_renderer import playwright_available, render_html_to_png_ondemand
from app.cg.native import native_cg_manager
from app.config import get_settings
from app.db.database import get_db
from app.db.models import CgTemplate, User

router = APIRouter(prefix="/api/cg", tags=["cg"])


def _serialize(t: CgTemplate) -> dict:
    try:
        cfg = json.loads(t.config_json or "{}")
    except json.JSONDecodeError:
        cfg = {}
    return {
        "id": t.id,
        "name": t.name,
        "cg_type": t.cg_type,
        "backend": t.backend,
        "layer_index": t.layer_index,
        "position_x": t.position_x,
        "position_y": t.position_y,
        "width": t.width,
        "height": t.height,
        "config": cfg,
        "html_source": t.html_source,
        "cached_asset_path": t.cached_asset_path,
        "is_visible": t.is_visible,
        "updated_at": t.updated_at.isoformat() if t.updated_at else None,
    }


class CgCreateRequest(BaseModel):
    name: str
    cg_type: str = "lower_third"
    backend: str = "native"
    layer_index: int = 2
    position_x: int = 80
    position_y: int = 840
    width: int = 820
    height: int = 128
    config: dict[str, Any] = {}
    html_source: str = ""


class CgUpdateRequest(BaseModel):
    name: str | None = None
    layer_index: int | None = None
    position_x: int | None = None
    position_y: int | None = None
    width: int | None = None
    height: int | None = None
    config: dict[str, Any] | None = None
    html_source: str | None = None
    is_visible: bool | None = None


def _maybe_restart_compositor(cg_type: str) -> None:
    if cg_type in ("clock", "logo", "logo_live", "html_custom"):
        try:
            from app.engine.compositor import compositor
            compositor.restart()
        except Exception:
            pass


@router.get("/templates")
def list_templates(
    _: User = Depends(require_role("viewer")),
    db: Session = Depends(get_db),
):
    rows = db.execute(select(CgTemplate).order_by(CgTemplate.layer_index, CgTemplate.id)).scalars().all()
    fonts_dir = Path(get_settings().fonts_dir)
    fonts = sorted(f.name for f in fonts_dir.glob("*") if f.suffix.lower() in (".ttf", ".otf")) if fonts_dir.exists() else []
    return {
        "templates": [_serialize(r) for r in rows],
        "backend": get_settings().cg_backend,
        "html_ondemand_available": playwright_available(),
        "fonts": fonts,
    }


@router.post("/fonts/upload")
async def upload_font(
    file: UploadFile = File(...),
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    name = os.path.basename(file.filename or "font.ttf")
    ext = Path(name).suffix.lower()
    if ext not in (".ttf", ".otf"):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ file font .ttf hoặc .otf")
    out_path = Path(get_settings().fonts_dir) / name
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as f:
        while chunk := await file.read(1024 * 256):
            f.write(chunk)
    record_audit(db, user, "cg_upload_font", f"file={name}")
    _maybe_restart_compositor("clock")
    return {"ok": True, "font": name}


@router.post("/templates")
def create_template(
    payload: CgCreateRequest,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    tpl = CgTemplate(
        name=payload.name.strip(),
        cg_type=payload.cg_type,
        backend=payload.backend,
        layer_index=payload.layer_index,
        position_x=payload.position_x,
        position_y=payload.position_y,
        width=payload.width,
        height=payload.height,
        config_json=json.dumps(payload.config, ensure_ascii=False),
        html_source=payload.html_source,
        is_visible=False,
    )
    db.add(tpl)
    db.flush()
    record_audit(db, user, "cg_create", f"id={tpl.id} name={tpl.name}")
    return _serialize(tpl)


@router.patch("/templates/{tpl_id}")
def update_template(
    tpl_id: int,
    payload: CgUpdateRequest,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    tpl = db.get(CgTemplate, tpl_id)
    if not tpl:
        raise HTTPException(status_code=404, detail="Không tìm thấy mẫu CG")
    if payload.name is not None:
        tpl.name = payload.name.strip()
    if payload.layer_index is not None:
        tpl.layer_index = payload.layer_index
    if payload.position_x is not None:
        tpl.position_x = payload.position_x
    if payload.position_y is not None:
        tpl.position_y = payload.position_y
    if payload.width is not None:
        tpl.width = payload.width
    if payload.height is not None:
        tpl.height = payload.height
    if payload.config is not None:
        tpl.config_json = json.dumps(payload.config, ensure_ascii=False)
    if payload.html_source is not None:
        tpl.html_source = payload.html_source
    if payload.is_visible is not None:
        tpl.is_visible = payload.is_visible
    cg_type = tpl.cg_type
    db.commit()
    native_cg_manager.sync_from_db()
    _maybe_restart_compositor(cg_type)
    record_audit(db, user, "cg_update", f"id={tpl.id} visible={tpl.is_visible}")
    return _serialize(tpl)


@router.post("/templates/{tpl_id}/toggle")
def toggle_template(
    tpl_id: int,
    user: User = Depends(require_role("operator")),
    db: Session = Depends(get_db),
):
    tpl = db.get(CgTemplate, tpl_id)
    if not tpl:
        raise HTTPException(status_code=404, detail="Không tìm thấy mẫu CG")
    tpl.is_visible = not tpl.is_visible
    cg_type = tpl.cg_type
    db.commit()
    native_cg_manager.sync_from_db()
    _maybe_restart_compositor(cg_type)
    record_audit(db, user, "cg_toggle", f"id={tpl.id} visible={tpl.is_visible}")
    return _serialize(tpl)


@router.post("/templates/{tpl_id}/render-html")
def render_html_template(
    tpl_id: int,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    tpl = db.get(CgTemplate, tpl_id)
    if not tpl:
        raise HTTPException(status_code=404, detail="Không tìm thấy mẫu CG")
    try:
        out_path = render_html_to_png_ondemand(tpl.id, tpl.html_source, width=1920, height=1080)
    except RuntimeError as exc:
        raise HTTPException(status_code=501, detail=str(exc))
    tpl.cached_asset_path = str(out_path)
    tpl.backend = "html_ondemand"
    cg_type = tpl.cg_type
    db.commit()
    native_cg_manager.sync_from_db()
    _maybe_restart_compositor(cg_type)
    record_audit(db, user, "cg_render_html", f"id={tpl.id}")
    return _serialize(tpl)


@router.post("/templates/{tpl_id}/upload-asset")
async def upload_cg_asset(
    tpl_id: int,
    file: UploadFile = File(...),
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    tpl = db.get(CgTemplate, tpl_id)
    if not tpl:
        raise HTTPException(status_code=404, detail="Không tìm thấy mẫu CG")
    ext = Path(file.filename or "logo.png").suffix.lower()
    if ext not in (".png", ".apng", ".gif", ".webp", ".webm", ".mov"):
        raise HTTPException(status_code=400, detail="Chỉ hỗ trợ PNG, APNG, GIF, WebP, WebM, MOV")
    out_path = Path(get_settings().cg_cache_dir) / f"cg_asset_{tpl_id}_{int(datetime.now(timezone.utc).timestamp())}{ext}"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with out_path.open("wb") as f:
        while chunk := await file.read(1024 * 256):
            f.write(chunk)
    tpl.cached_asset_path = str(out_path)
    cg_type = tpl.cg_type
    db.commit()
    native_cg_manager.sync_from_db()
    _maybe_restart_compositor(cg_type)
    record_audit(db, user, "cg_upload_asset", f"id={tpl.id} file={out_path.name}")
    return _serialize(tpl)


@router.delete("/templates/{tpl_id}")
def delete_template(
    tpl_id: int,
    user: User = Depends(require_role("editor")),
    db: Session = Depends(get_db),
):
    tpl = db.get(CgTemplate, tpl_id)
    if not tpl:
        raise HTTPException(status_code=404, detail="Không tìm thấy mẫu CG")
    cg_type = tpl.cg_type
    if tpl.cached_asset_path and os.path.exists(tpl.cached_asset_path):
        try:
            os.remove(tpl.cached_asset_path)
        except OSError:
            pass
    db.delete(tpl)
    db.commit()
    native_cg_manager.sync_from_db()
    _maybe_restart_compositor(cg_type)
    record_audit(db, user, "cg_delete", f"id={tpl_id}")
    return {"ok": True}
