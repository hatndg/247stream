from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Optional

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import MediaAsset

_GDRIVE_PATTERNS = [
    re.compile(r"/file/d/([a-zA-Z0-9_-]{10,})"),
    re.compile(r"[?&]id=([a-zA-Z0-9_-]{10,})"),
    re.compile(r"^([a-zA-Z0-9_-]{20,})$"),
]


def extract_gdrive_file_id(url_or_id: str) -> Optional[str]:
    text = (url_or_id or "").strip()
    for pat in _GDRIVE_PATTERNS:
        m = pat.search(text)
        if m:
            return m.group(1)
    return None


def _get_service_account_token() -> Optional[str]:
    """Optional OAuth2 token when GOOGLE_SERVICE_ACCOUNT_JSON is provided."""
    raw = get_settings().google_service_account_json.strip()
    if not raw:
        return None
    try:
        import json
        from google.oauth2 import service_account  # type: ignore
        from google.auth.transport.requests import Request  # type: ignore

        info = json.loads(raw) if raw.startswith("{") else json.loads(Path(raw).read_text("utf-8"))
        creds = service_account.Credentials.from_service_account_info(
            info, scopes=["https://www.googleapis.com/auth/drive.readonly"]
        )
        creds.refresh(Request())
        return creds.token
    except Exception:
        return None


def download_gdrive_file(url_or_id: str, dest_path: Path, timeout: int = 300) -> Path:
    file_id = extract_gdrive_file_id(url_or_id)
    if not file_id:
        raise ValueError("Không trích xuất được Google Drive File ID hợp lệ")

    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")

    token = _get_service_account_token()
    if token:
        dl_url = f"https://www.googleapis.com/drive/v3/files/{file_id}?alt=media"
        headers = {"Authorization": f"Bearer {token}"}
    else:
        dl_url = f"https://drive.usercontent.google.com/download?id={file_id}&export=download&confirm=t"
        headers = {"User-Agent": "247stream-mam/2.0"}

    with httpx.Client(follow_redirects=True, timeout=timeout) as client:
        with client.stream("GET", dl_url, headers=headers) as resp:
            resp.raise_for_status()
            ctype = resp.headers.get("content-type", "")
            if "text/html" in ctype and not token:
                raise RuntimeError(
                    "Google Drive trả về trang HTML (file riêng tư hoặc vượt quota). "
                    "Hãy chia sẻ công khai 'Anyone with the link' hoặc cấu hình GOOGLE_SERVICE_ACCOUNT_JSON."
                )
            with tmp_path.open("wb") as f:
                for chunk in resp.iter_bytes(chunk_size=1024 * 512):
                    if chunk:
                        f.write(chunk)

    os.replace(tmp_path, dest_path)
    return dest_path


def get_dir_size_bytes(directory: Path) -> int:
    total = 0
    if not directory.exists():
        return 0
    for root, _dirs, files in os.walk(directory):
        for fn in files:
            fp = os.path.join(root, fn)
            try:
                total += os.path.getsize(fp)
            except OSError:
                continue
    return total


def enforce_disk_quota(db: Session, quota_gb: float | None = None, protect_asset_id: int | None = None) -> list[int]:
    """Evict oldest cached Google Drive assets (LRU) when media + normalized dirs exceed quota."""
    settings = get_settings()
    limit_bytes = int((quota_gb if quota_gb is not None else settings.disk_quota_gb) * (1024**3))
    used = get_dir_size_bytes(Path(settings.media_dir)) + get_dir_size_bytes(settings.normalized_dir)
    if used <= limit_bytes:
        return []

    evicted: list[int] = []
    candidates = (
        db.execute(
            select(MediaAsset)
            .where(MediaAsset.source_type == "gdrive", MediaAsset.category != "slate")
            .order_by(MediaAsset.last_used_at.asc().nullsfirst(), MediaAsset.id.asc())
        )
        .scalars()
        .all()
    )
    for asset in candidates:
        if used <= limit_bytes:
            break
        if protect_asset_id and asset.id == protect_asset_id:
            continue
        for p in (asset.local_path, asset.normalized_path):
            if p and os.path.exists(p):
                try:
                    sz = os.path.getsize(p)
                    os.remove(p)
                    used -= sz
                except OSError:
                    pass
        asset.local_path = None
        asset.normalized_path = None
        asset.status = "missing"
        evicted.append(asset.id)
    return evicted
