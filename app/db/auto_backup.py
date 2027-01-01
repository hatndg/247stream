from __future__ import annotations

import hashlib
import json
import os
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text

from app.config import get_settings
from app.db.backup import decrypt_bundle, encrypt_bundle
from app.db.database import db_session, get_engine
from app.db.models import (
    AdBlock,
    AdBlockItem,
    CgTemplate,
    Destination,
    LiveSlot,
    MediaAsset,
    RelaySource,
    RundownItem,
    Setting,
)


def _snapshot_path() -> Path:
    return get_settings().backups_dir / "auto_snapshot.json"


def _prev_snapshot_path() -> Path:
    return get_settings().backups_dir / "auto_snapshot.prev.json"


def export_full_state(session) -> dict[str, Any]:
    """Export complete broadcast state so crash recovery loses zero settings, media refs, rundown, or destinations."""
    return {
        "settings": [
            {"key": s.key, "value_json": s.value_json}
            for s in session.execute(select(Setting)).scalars().all()
        ],
        "destinations": [
            {
                "id": d.id,
                "name": d.name,
                "platform": d.platform,
                "protocol": d.protocol,
                "url": d.url,
                "stream_key_enc": d.stream_key_enc,
                "scte35_enabled": d.scte35_enabled,
                "enabled": d.enabled,
            }
            for d in session.execute(select(Destination).order_by(Destination.id)).scalars().all()
        ],
        "cg_templates": [
            {
                "id": t.id,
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
                "cached_asset_path": t.cached_asset_path,
                "animation_spec": t.animation_spec,
                "is_visible": t.is_visible,
            }
            for t in session.execute(select(CgTemplate).order_by(CgTemplate.id)).scalars().all()
        ],
        "live_slots": [
            {
                "id": l.id,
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
            for l in session.execute(select(LiveSlot).order_by(LiveSlot.id)).scalars().all()
        ],
        "media_assets": [
            {
                "id": m.id,
                "title": m.title,
                "source_type": m.source_type,
                "source_ref": m.source_ref,
                "local_path": m.local_path,
                "normalized_path": m.normalized_path,
                "category": m.category,
                "duration_ms": m.duration_ms,
                "width": m.width,
                "height": m.height,
                "fps": m.fps,
                "codec_v": m.codec_v,
                "codec_a": m.codec_a,
                "in_ms": m.in_ms,
                "out_ms": m.out_ms,
                "file_size": m.file_size,
                "status": m.status,
            }
            for m in session.execute(select(MediaAsset).order_by(MediaAsset.id)).scalars().all()
        ],
        "ad_blocks": [
            {
                "id": b.id,
                "name": b.name,
                "target_duration_ms": b.target_duration_ms,
                "scte35_splice_id": b.scte35_splice_id,
                "pre_roll_sec": b.pre_roll_sec,
                "auto_fill_filler": b.auto_fill_filler,
            }
            for b in session.execute(select(AdBlock).order_by(AdBlock.id)).scalars().all()
        ],
        "ad_block_items": [
            {
                "id": i.id,
                "ad_block_id": i.ad_block_id,
                "asset_id": i.asset_id,
                "position": i.position,
            }
            for i in session.execute(select(AdBlockItem).order_by(AdBlockItem.id)).scalars().all()
        ],
        "relay_sources": [
            {
                "id": rs.id,
                "name": rs.name,
                "source_url": rs.source_url,
                "protocol": rs.protocol,
                "user_agent": rs.user_agent,
                "referer": rs.referer,
                "use_live_logo": rs.use_live_logo,
                "auto_reconnect": rs.auto_reconnect,
                "is_enabled": rs.is_enabled,
            }
            for rs in session.execute(select(RelaySource).order_by(RelaySource.id)).scalars().all()
        ],
        "rundown_items": [
            {
                "id": r.id,
                "position": r.position,
                "title": r.title,
                "item_type": r.item_type,
                "asset_id": r.asset_id,
                "ad_block_id": r.ad_block_id,
                "live_slot_id": r.live_slot_id,
                "cg_template_id": r.cg_template_id,
                "relay_source_id": r.relay_source_id,
                "start_mode": r.start_mode,
                "scheduled_at": r.scheduled_at.isoformat() if r.scheduled_at else None,
                "planned_duration_ms": r.planned_duration_ms,
                "loop_count": r.loop_count,
                "payload_json": r.payload_json,
                "status": "queued" if r.status == "playing" else r.status,
            }
            for r in session.execute(select(RundownItem).order_by(RundownItem.position, RundownItem.id)).scalars().all()
        ],
    }


def _restore_full_state(session, snapshot: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}

    for item in snapshot.get("settings", []):
        row = session.get(Setting, item["key"])
        if row:
            row.value_json = item["value_json"]
        else:
            session.add(Setting(key=item["key"], value_json=item["value_json"]))
    counts["settings"] = len(snapshot.get("settings", []))

    for model, key in (
        (MediaAsset, "media_assets"),
        (LiveSlot, "live_slots"),
        (RelaySource, "relay_sources"),
        (AdBlock, "ad_blocks"),
        (AdBlockItem, "ad_block_items"),
        (CgTemplate, "cg_templates"),
        (Destination, "destinations"),
    ):
        rows = snapshot.get(key, [])
        if rows:
            session.query(model).delete()
            for r in rows:
                session.add(model(**r))
            counts[key] = len(rows)

    rd_rows = snapshot.get("rundown_items", [])
    if rd_rows:
        session.query(RundownItem).delete()
        for r in rd_rows:
            item = dict(r)
            if item.get("scheduled_at"):
                try:
                    item["scheduled_at"] = datetime.fromisoformat(item["scheduled_at"])
                except ValueError:
                    item["scheduled_at"] = None
            if item.get("status") == "playing":
                item["status"] = "queued"
            session.add(RundownItem(**item))
        counts["rundown_items"] = len(rd_rows)

    session.flush()
    return counts


def check_db_integrity() -> bool:
    try:
        eng = get_engine()
        with eng.connect() as conn:
            res = conn.execute(text("PRAGMA integrity_check;")).scalar()
            return str(res).lower() == "ok"
    except Exception:
        return False


def recover_stuck_playback_on_boot() -> int:
    """Reset rundown items stuck in 'playing' after an unexpected crash back to 'queued'
    so the scheduler immediately resumes broadcasting automatically."""
    recovered = 0
    with db_session() as db:
        stuck = db.execute(select(RundownItem).where(RundownItem.status == "playing")).scalars().all()
        for item in stuck:
            item.status = "queued"
            recovered += 1
        # Also clear stale online status on live slots after crash
        for slot in db.execute(select(LiveSlot).where(LiveSlot.is_online.is_(True))).scalars().all():
            slot.is_online = False
    if recovered:
        print(f"[AutoRecovery] Reset {recovered} interrupted rundown item(s) to 'queued' to resume broadcast.")
    return recovered


class AutoBackupManager:
    """Periodically persists an encrypted atomic state snapshot (with .prev rollback copy)
    and auto-restores cleanly if SQLite is ever wiped or corrupted on crash."""

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_hash: str = ""
        self.last_saved_at: str | None = None

    def save_now(self, force: bool = False) -> bool:
        settings = get_settings()
        with db_session() as db:
            state = export_full_state(db)
        serialized = json.dumps(state, sort_keys=True, ensure_ascii=False, default=str)
        digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
        if not force and digest == self._last_hash:
            return False

        snap = _snapshot_path()
        prev = _prev_snapshot_path()
        snap.parent.mkdir(parents=True, exist_ok=True)
        tmp = snap.with_suffix(".json.tmp")
        bundle = encrypt_bundle(state, settings.secret_key)
        tmp.write_text(json.dumps(bundle, ensure_ascii=False), encoding="utf-8")

        if snap.exists():
            shutil.copy2(snap, prev)
        os.replace(tmp, snap)
        self._last_hash = digest
        self.last_saved_at = datetime.now(timezone.utc).isoformat()
        return True

    def try_restore_if_empty(self) -> dict[str, int] | None:
        """If DB has zero destinations/rundown/assets (e.g., wiped/rebuilt after crash),
        auto-restore from encrypted auto_snapshot.json (or .prev backup)."""
        settings = get_settings()
        with db_session() as db:
            has_data = (
                (db.execute(select(func.count(Destination.id))).scalar() or 0) > 0
                or (db.execute(select(func.count(RundownItem.id))).scalar() or 0) > 0
                or (db.execute(select(func.count(MediaAsset.id))).scalar() or 0) > 0
            )
        if has_data:
            return None

        for candidate in (_snapshot_path(), _prev_snapshot_path()):
            if not candidate.exists():
                continue
            try:
                bundle = json.loads(candidate.read_text(encoding="utf-8"))
                snapshot = decrypt_bundle(bundle, settings.secret_key)
                if snapshot:
                    with db_session() as db:
                        counts = _restore_full_state(db, snapshot)
                    print(f"[AutoRecovery] Restored full state from {candidate.name}: {counts}")
                    return counts
            except Exception as exc:
                print(f"[AutoRecovery] Failed reading {candidate.name}: {exc}")
        return None

    def start(self, interval_sec: float = 30.0) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._loop, args=(interval_sec,), daemon=True, name="auto-backup"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        try:
            self.save_now(force=False)
        except Exception:
            pass

    def _loop(self, interval_sec: float) -> None:
        while not self._stop_event.is_set():
            try:
                self.save_now(force=False)
            except Exception as exc:
                print(f"[AutoBackup] Save warning: {exc}")
            self._stop_event.wait(interval_sec)


auto_backup_manager = AutoBackupManager()
