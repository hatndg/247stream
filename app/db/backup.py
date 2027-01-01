from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timezone
from typing import Any

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import (
    AdBlock,
    AdBlockItem,
    CgTemplate,
    Destination,
    LiveSlot,
    MediaAsset,
    RundownItem,
    Setting,
)


def derive_key(password: str, salt: bytes) -> bytes:
    kdf = PBKDF2HMAC(
        algorithm=hashes.SHA256(),
        length=32,
        salt=salt,
        iterations=100_000,
    )
    return base64.urlsafe_b64encode(kdf.derive(password.encode("utf-8")))


def encrypt_bundle(payload: dict[str, Any], password: str) -> dict[str, str]:
    salt = os.urandom(16)
    f = Fernet(derive_key(password, salt))
    data = f.encrypt(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
    return {
        "version": "2.0",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "salt": base64.b64encode(salt).decode("utf-8"),
        "data": base64.b64encode(data).decode("utf-8"),
    }


def decrypt_bundle(bundle: dict[str, Any], password: str) -> dict[str, Any] | None:
    try:
        salt = base64.b64decode(bundle["salt"])
        data = base64.b64decode(bundle["data"])
        f = Fernet(derive_key(password, salt))
        return json.loads(f.decrypt(data).decode("utf-8"))
    except (InvalidToken, KeyError, TypeError, ValueError, json.JSONDecodeError):
        return None


def export_config_snapshot(session: Session) -> dict[str, Any]:
    return {
        "settings": [
            {"key": s.key, "value_json": s.value_json}
            for s in session.execute(select(Setting)).scalars().all()
        ],
        "destinations": [
            {
                "name": d.name,
                "platform": d.platform,
                "protocol": d.protocol,
                "url": d.url,
                "stream_key_enc": d.stream_key_enc,
                "scte35_enabled": d.scte35_enabled,
                "enabled": d.enabled,
            }
            for d in session.execute(select(Destination)).scalars().all()
        ],
        "cg_templates": [
            {
                "name": t.name,
                "cg_type": t.cg_type,
                "backend": t.backend,
                "layer_index": t.layer_index,
                "position_x": t.position_x,
                "position_y": t.position_y,
                "width": t.width,
                "height": t.height,
                "config_json": t.config_json,
                "html_source": t.html_source,
                "animation_spec": t.animation_spec,
                "is_visible": t.is_visible,
            }
            for t in session.execute(select(CgTemplate)).scalars().all()
        ],
        "live_slots": [
            {
                "name": l.name,
                "ingest_path": l.ingest_path,
                "stream_key_hash": l.stream_key_hash,
                "stream_key_enc": l.stream_key_enc,
                "srt_passphrase_enc": l.srt_passphrase_enc,
                "auto_on_connect": l.auto_on_connect,
                "grace_timeout_sec": l.grace_timeout_sec,
                "priority": l.priority,
                "is_enabled": l.is_enabled,
            }
            for l in session.execute(select(LiveSlot)).scalars().all()
        ],
        "media_assets": [
            {
                "title": m.title,
                "source_type": m.source_type,
                "source_ref": m.source_ref,
                "local_path": m.local_path,
                "category": m.category,
                "duration_ms": m.duration_ms,
                "in_ms": m.in_ms,
                "out_ms": m.out_ms,
            }
            for m in session.execute(select(MediaAsset)).scalars().all()
        ],
        "ad_blocks": [
            {
                "name": b.name,
                "target_duration_ms": b.target_duration_ms,
                "scte35_splice_id": b.scte35_splice_id,
                "pre_roll_sec": b.pre_roll_sec,
                "auto_fill_filler": b.auto_fill_filler,
            }
            for b in session.execute(select(AdBlock)).scalars().all()
        ],
        "rundown_items": [
            {
                "position": r.position,
                "title": r.title,
                "item_type": r.item_type,
                "start_mode": r.start_mode,
                "planned_duration_ms": r.planned_duration_ms,
                "loop_count": r.loop_count,
                "payload_json": r.payload_json,
            }
            for r in session.execute(select(RundownItem).order_by(RundownItem.position)).scalars().all()
        ],
    }


def restore_config_snapshot(session: Session, snapshot: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in snapshot.get("settings", []):
        row = session.get(Setting, item["key"])
        if row:
            row.value_json = item["value_json"]
        else:
            session.add(Setting(key=item["key"], value_json=item["value_json"]))
    counts["settings"] = len(snapshot.get("settings", []))

    if "destinations" in snapshot:
        session.query(Destination).delete()
        for d in snapshot["destinations"]:
            session.add(Destination(**d))
        counts["destinations"] = len(snapshot["destinations"])

    if "cg_templates" in snapshot:
        session.query(CgTemplate).delete()
        for t in snapshot["cg_templates"]:
            session.add(CgTemplate(**t))
        counts["cg_templates"] = len(snapshot["cg_templates"])

    if "live_slots" in snapshot:
        session.query(LiveSlot).delete()
        for l in snapshot["live_slots"]:
            session.add(LiveSlot(**l))
        counts["live_slots"] = len(snapshot["live_slots"])

    return counts
