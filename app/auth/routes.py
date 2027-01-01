from __future__ import annotations

import json
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.security import (
    ROLE_LEVELS,
    create_session_token,
    get_current_user,
    hash_password,
    record_audit,
    require_role,
    verify_password,
)
from app.config import get_settings
from app.db.backup import decrypt_bundle, encrypt_bundle, export_config_snapshot, restore_config_snapshot
from app.db.database import get_db
from app.db.models import AuditLog, User

router = APIRouter(prefix="/api", tags=["auth"])


class LoginRequest(BaseModel):
    username: str
    password: str


class ChangePasswordRequest(BaseModel):
    current_password: str
    new_password: str = Field(min_length=6)


class CreateUserRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=6)
    role: str = "viewer"


class UpdateUserRequest(BaseModel):
    role: str | None = None
    is_active: bool | None = None
    password: str | None = None


@router.post("/auth/login")
def login(payload: LoginRequest, response: Response, db: Session = Depends(get_db)):
    user = db.execute(select(User).where(User.username == payload.username.strip())).scalar_one_or_none()
    if not user or not user.is_active or not verify_password(payload.password, user.password_hash):
        raise HTTPException(status_code=401, detail="Sai tên đăng nhập hoặc mật khẩu")

    user.last_login_at = datetime.now(timezone.utc)
    token = create_session_token(user.id, user.username, user.role)
    settings = get_settings()
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        max_age=settings.session_max_age,
        httponly=True,
        samesite="lax",
    )
    record_audit(db, user, "login", f"Logged in ({user.role})")
    return {
        "id": user.id,
        "username": user.username,
        "role": user.role,
        "must_change_password": user.must_change_password,
    }


@router.post("/auth/logout")
def logout(response: Response):
    response.delete_cookie(get_settings().session_cookie_name)
    return {"ok": True}


@router.get("/auth/me")
def me(user: User = Depends(get_current_user)):
    return {
        "id": user.id,
        "username": user.username,
        "role": user.role,
        "must_change_password": user.must_change_password,
    }


@router.post("/auth/change-password")
def change_password(
    payload: ChangePasswordRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    if not verify_password(payload.current_password, user.password_hash):
        raise HTTPException(status_code=400, detail="Mật khẩu hiện tại không đúng")
    user.password_hash = hash_password(payload.new_password)
    user.must_change_password = False
    record_audit(db, user, "password_change")
    return {"ok": True}


@router.get("/users")
def list_users(_: User = Depends(require_role("admin")), db: Session = Depends(get_db)):
    users = db.execute(select(User).order_by(User.id)).scalars().all()
    return [
        {
            "id": u.id,
            "username": u.username,
            "role": u.role,
            "is_active": u.is_active,
            "must_change_password": u.must_change_password,
            "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
        }
        for u in users
    ]


@router.post("/users")
def create_user(
    payload: CreateUserRequest,
    admin: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    if payload.role not in ROLE_LEVELS:
        raise HTTPException(status_code=400, detail="Role không hợp lệ")
    if db.execute(select(User).where(User.username == payload.username.strip())).scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Tên người dùng đã tồn tại")
    user = User(
        username=payload.username.strip(),
        password_hash=hash_password(payload.password),
        role=payload.role,
        is_active=True,
    )
    db.add(user)
    db.flush()
    record_audit(db, admin, "user_create", f"{user.username} ({user.role})")
    return {"id": user.id, "username": user.username, "role": user.role}


@router.patch("/users/{user_id}")
def update_user(
    user_id: int,
    payload: UpdateUserRequest,
    admin: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Không tìm thấy người dùng")
    if payload.role is not None:
        if payload.role not in ROLE_LEVELS:
            raise HTTPException(status_code=400, detail="Role không hợp lệ")
        user.role = payload.role
    if payload.is_active is not None:
        if user.id == admin.id and not payload.is_active:
            raise HTTPException(status_code=400, detail="Không thể tự khóa tài khoản đang đăng nhập")
        user.is_active = payload.is_active
    if payload.password:
        user.password_hash = hash_password(payload.password)
    record_audit(db, admin, "user_update", f"id={user.id}")
    return {"ok": True}


@router.delete("/users/{user_id}")
def delete_user(
    user_id: int,
    admin: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    if user_id == admin.id:
        raise HTTPException(status_code=400, detail="Không thể tự xóa chính mình")
    user = db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="Không tìm thấy người dùng")
    db.delete(user)
    record_audit(db, admin, "user_delete", f"username={user.username}")
    return {"ok": True}


@router.post("/backup/export")
def export_backup(
    password: str = Form(..., min_length=4),
    admin: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    snapshot = export_config_snapshot(db)
    bundle = encrypt_bundle(snapshot, password)
    record_audit(db, admin, "backup_export")
    return JSONResponse(
        content=bundle,
        headers={"Content-Disposition": 'attachment; filename="247stream_backup.json"'},
    )


@router.post("/backup/restore")
async def import_backup(
    password: str = Form(...),
    backup_file: UploadFile = File(...),
    admin: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    raw = await backup_file.read()
    try:
        bundle = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise HTTPException(status_code=400, detail="File backup không hợp lệ")
    snapshot = decrypt_bundle(bundle, password)
    if snapshot is None:
        raise HTTPException(status_code=400, detail="Sai mật khẩu hoặc file backup bị hỏng")
    counts = restore_config_snapshot(db, snapshot)
    record_audit(db, admin, "backup_restore", json.dumps(counts))
    return {"ok": True, "restored": counts}


@router.get("/audit-logs")
def list_audit_logs(
    limit: int = 100,
    _: User = Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    rows = (
        db.execute(select(AuditLog).order_by(AuditLog.id.desc()).limit(min(limit, 500)))
        .scalars()
        .all()
    )
    return [
        {
            "id": r.id,
            "username": r.username,
            "action": r.action,
            "detail": r.detail,
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]
