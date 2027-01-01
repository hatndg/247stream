from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.cg.native import native_cg_manager
from app.config import get_settings
from app.db.database import db_session, get_setting
from app.db.models import AdBlock, AsRunLog, CgTemplate, LiveSlot, MediaAsset, RelaySource, RundownItem
from app.engine.scte35 import Scte35Cue, apply_cue_to_hls_file
from app.engine.state import OnAirState, state_hub
from app.engine.switcher import SourceSpec, switcher


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def select_next_rundown_item(db: Session, now: datetime | None = None) -> RundownItem | None:
    """Etere-style item picker: hard-start due items win first, then sequential queued items."""
    ref = now or _utc_now()
    queued = list(
        db.execute(
            select(RundownItem)
            .where(RundownItem.status == "queued")
            .order_by(RundownItem.position.asc(), RundownItem.id.asc())
        )
        .scalars()
        .all()
    )
    if not queued:
        return None

    # 1. Hard/soft scheduled items that are due now
    due_scheduled = []
    for item in queued:
        if item.start_mode in ("hard", "soft") and item.scheduled_at:
            sched = item.scheduled_at
            if sched.tzinfo is None:
                sched = sched.replace(tzinfo=timezone.utc)
            if sched <= ref:
                due_scheduled.append((0 if item.start_mode == "hard" else 1, sched, item))
    if due_scheduled:
        due_scheduled.sort(key=lambda t: (t[0], t[1]))
        return due_scheduled[0][2]

    # 2. Otherwise pick the next sequential item
    return queued[0]


def resolve_ad_block_plan(db: Session, ad_block: AdBlock) -> tuple[list[tuple[str, SourceSpec]], int]:
    """Build ordered list of ad clips + optional filler padding to meet target_duration_ms."""
    plan: list[tuple[str, SourceSpec]] = []
    accumulated_ms = 0

    for item in ad_block.items:
        asset = item.asset
        if not asset:
            continue
        path = asset.playback_path
        if not path:
            continue
        if asset.source_type in ("local", "gdrive") and not os.path.exists(path):
            continue
        dur = asset.effective_duration_ms or 15000
        plan.append(
            (
                asset.title,
                SourceSpec(
                    kind="url" if asset.source_type == "url" else "file",
                    path=path,
                    title=asset.title,
                    in_ms=asset.in_ms or 0,
                    out_ms=asset.out_ms,
                ),
            )
        )
        accumulated_ms += dur

    # Auto-fill remaining gap with a filler asset if enabled
    remaining_ms = max(0, (ad_block.target_duration_ms or 0) - accumulated_ms)
    if ad_block.auto_fill_filler and remaining_ms >= 1000:
        filler = db.execute(
            select(MediaAsset).where(MediaAsset.category == "filler", MediaAsset.status == "ready").limit(1)
        ).scalar_one_or_none()
        if filler and filler.playback_path and (
            filler.source_type == "url" or os.path.exists(filler.playback_path)
        ):
            plan.append(
                (
                    f"Filler: {filler.title}",
                    SourceSpec(
                        kind="url" if filler.source_type == "url" else "file",
                        path=filler.playback_path,
                        title=filler.title,
                        max_duration_sec=remaining_ms / 1000.0,
                    ),
                )
            )
        else:
            plan.append(
                (
                    "Filler Slate",
                    SourceSpec(kind="slate", title="Ad Break Slate", max_duration_sec=remaining_ms / 1000.0),
                )
            )
        accumulated_ms += remaining_ms

    return plan, accumulated_ms


class PlayoutScheduler:
    """24/7 Etere-style broadcast automation loop driving GaplessSwitcher."""

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="playout-scheduler")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        switcher.abort_current()

    def _log_as_run(
        self,
        event_type: str,
        title: str,
        source_ref: str,
        started_at: datetime,
        rundown_item_id: int | None = None,
        scte35_id: int | None = None,
        reason: str = "",
    ) -> None:
        ended_at = _utc_now()
        dur_ms = max(0, int((ended_at - started_at).total_seconds() * 1000))
        with db_session() as db:
            db.add(
                AsRunLog(
                    rundown_item_id=rundown_item_id,
                    event_type=event_type,
                    title=title,
                    source_ref=source_ref,
                    started_at=started_at,
                    ended_at=ended_at,
                    duration_ms=dur_ms,
                    scte35_id=scte35_id,
                    reason=reason,
                )
            )

    def _play_live_override(self, slot_id: int, reason: str = "manual") -> None:
        settings = get_settings()
        with db_session() as db:
            slot = db.get(LiveSlot, slot_id)
            if not slot or not slot.is_enabled:
                return
            name = slot.name
            ingest_path = slot.ingest_path
            grace = max(1, slot.grace_timeout_sec or 3)

        live_url = f"rtmp://127.0.0.1:{settings.rtmp_port}/{ingest_path}"
        started = _utc_now()
        state_hub.manual_return_event.clear()
        state_hub.update(
            on_air_state=OnAirState.LIVE_OVERRIDE.value,
            current_title=f"LIVE: {name}",
            current_source=ingest_path,
            current_live_slot_id=slot_id,
            current_rundown_id=None,
            current_ad_block_id=None,
            started_at_ts=time.time(),
            expected_duration_ms=0,
        )
        try:
            from app.engine.compositor import compositor
            compositor.restart()
        except Exception:
            pass

        # Keep trying briefly inside grace timeout if live reconnects
        while not self._stop_event.is_set() and not state_hub.manual_return_event.is_set():
            switcher.play_source(SourceSpec(kind="live", path=live_url, title=name), stop_flag=self._stop_event)
            if state_hub.manual_return_event.is_set() or self._stop_event.is_set():
                break
            # Grace wait before returning to automation
            time.sleep(grace)
            with db_session() as db:
                slot = db.get(LiveSlot, slot_id)
                still_online = bool(slot and slot.is_online)
            if not still_online:
                break

        self._log_as_run("live_override", f"LIVE: {name}", ingest_path, started, reason=reason)
        state_hub.update(current_live_slot_id=None, on_air_state=OnAirState.PLAYLIST.value)
        try:
            from app.engine.compositor import compositor
            compositor.restart()
        except Exception:
            pass

    def _play_ad_block(self, item_id: int, ad_block_id: int) -> None:
        settings = get_settings()
        with db_session() as db:
            block = db.get(AdBlock, ad_block_id)
            if not block:
                return
            splice_id = block.scte35_splice_id
            block_name = block.name
            plan, total_ms = resolve_ad_block_plan(db, block)

        started = _utc_now()
        state_hub.update(
            on_air_state=OnAirState.AD_BREAK.value,
            current_title=f"AD BREAK: {block_name}",
            current_rundown_id=item_id,
            current_ad_block_id=ad_block_id,
            current_scte35_id=splice_id,
            started_at_ts=time.time(),
            expected_duration_ms=total_ms,
        )

        # Emit HLS #EXT-X-CUE-OUT marker
        apply_cue_to_hls_file(
            settings.hls_dir / "master.m3u8",
            Scte35Cue(splice_event_id=splice_id, out_of_network=True, duration_sec=total_ms / 1000.0),
        )

        for title, spec in plan:
            if self._stop_event.is_set() or state_hub.skip_current_event.is_set():
                break
            state_hub.update(current_title=f"AD: {title}", current_source=spec.path)
            switcher.play_source(spec, stop_flag=self._stop_event)

        # Emit HLS #EXT-X-CUE-IN marker on return to program
        apply_cue_to_hls_file(
            settings.hls_dir / "master.m3u8",
            Scte35Cue(splice_event_id=splice_id, out_of_network=False),
        )

        self._log_as_run("ad_break", block_name, f"ad_block:{ad_block_id}", started, item_id, scte35_id=splice_id)
        state_hub.update(current_ad_block_id=None, current_scte35_id=None)

    def _play_relay(self, relay_id: int, reason: str = "manual", max_duration_sec: float | None = None) -> None:
        from app.mam.scanner import probe_media

        with db_session() as db:
            rs = db.get(RelaySource, relay_id)
            if not rs or not rs.is_enabled:
                return
            name = rs.name
            source_url = rs.source_url
            protocol = rs.protocol
            user_agent = rs.user_agent
            referer = rs.referer
            use_live_logo = bool(rs.use_live_logo)
            auto_reconnect = bool(rs.auto_reconnect)

        # Quick non-blocking audio detection so video-only RTSP streams get silent audio safely
        has_audio = True
        try:
            info = probe_media(source_url, timeout=6)
            if info.codec_v and not info.codec_a:
                has_audio = False
        except Exception:
            pass

        started = _utc_now()
        state_hub.manual_return_event.clear()
        state_hub.update(
            on_air_state=OnAirState.RELAY.value,
            current_title=f"TIẾP SÓNG ({protocol.upper()}): {name}",
            current_source=source_url,
            current_relay_id=relay_id,
            relay_use_live_logo=use_live_logo,
            current_live_slot_id=None,
            current_rundown_id=None,
            current_ad_block_id=None,
            started_at_ts=time.time(),
            expected_duration_ms=int(max_duration_sec * 1000) if max_duration_sec else 0,
        )
        try:
            from app.engine.compositor import compositor
            compositor.restart()
        except Exception:
            pass

        start_ts = time.time()
        while not self._stop_event.is_set() and not state_hub.manual_return_event.is_set() and not state_hub.skip_current_event.is_set():
            if state_hub.live_cut_request or state_hub.relay_cut_request:
                break
            remaining = None
            if max_duration_sec:
                remaining = max_duration_sec - (time.time() - start_ts)
                if remaining <= 0.5:
                    break

            switcher.play_source(
                SourceSpec(
                    kind="relay",
                    path=source_url,
                    title=name,
                    max_duration_sec=remaining,
                    user_agent=user_agent,
                    referer=referer,
                    has_audio=has_audio,
                ),
                stop_flag=self._stop_event,
            )
            if (
                not auto_reconnect
                or self._stop_event.is_set()
                or state_hub.manual_return_event.is_set()
                or state_hub.skip_current_event.is_set()
                or state_hub.live_cut_request
                or state_hub.relay_cut_request
            ):
                break
            if max_duration_sec and (time.time() - start_ts) >= max_duration_sec:
                break
            time.sleep(2.0)

        self._log_as_run("relay", f"TIẾP SÓNG: {name}", source_url, started, reason=reason)
        state_hub.update(current_relay_id=None, relay_use_live_logo=False, on_air_state=OnAirState.PLAYLIST.value)
        try:
            from app.engine.compositor import compositor
            compositor.restart()
        except Exception:
            pass

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            # Highest priority: Live Override
            cut_req = state_hub.pop_live_cut()
            if cut_req:
                state_hub.skip_current_event.clear()
                self._play_live_override(cut_req["slot_id"], reason=cut_req.get("reason", "manual"))
                continue

            # Next priority: Relay (HLS/RTSP/RTMP/SRT re-broadcast with branding)
            relay_req = state_hub.pop_relay_cut()
            if relay_req:
                state_hub.skip_current_event.clear()
                self._play_relay(relay_req["relay_id"], reason=relay_req.get("reason", "manual"))
                continue

            state_hub.skip_current_event.clear()

            with db_session() as db:
                item = select_next_rundown_item(db)
                if not item and get_setting(db, "loop_rundown", True):
                    # Reset played items back to queued for continuous 24/7 loop
                    played_items = list(
                        db.execute(select(RundownItem).where(RundownItem.status == "played")).scalars().all()
                    )
                    if played_items:
                        for pi in played_items:
                            pi.status = "queued"
                        db.flush()
                        item = select_next_rundown_item(db)

                if not item:
                    fallback_id = get_setting(db, "fallback_asset_id", None)
                    fallback_asset = db.get(MediaAsset, fallback_id) if fallback_id else None
                    fallback_path = fallback_asset.playback_path if fallback_asset else ""
                    fallback_kind = "file" if (fallback_path and os.path.exists(fallback_path)) else "slate"
                    item_info = None
                else:
                    item.status = "playing"
                    item.played_at = _utc_now()
                    item_info = {
                        "id": item.id,
                        "type": item.item_type,
                        "title": item.title,
                        "asset_id": item.asset_id,
                        "ad_block_id": item.ad_block_id,
                        "live_slot_id": item.live_slot_id,
                        "cg_template_id": item.cg_template_id,
                        "relay_source_id": item.relay_source_id,
                        "payload": item.payload_json,
                        "planned_duration_ms": item.planned_duration_ms,
                    }

            if not item_info:
                state_hub.update(
                    on_air_state=OnAirState.SLATE_FILLER.value,
                    current_title="Testcard / Chờ lịch phát sóng" if fallback_kind == "slate" else "Fallback Video",
                    current_source=fallback_path or "lavfi:smptehdbars",
                    current_rundown_id=None,
                    started_at_ts=time.time(),
                    expected_duration_ms=0,
                )
                switcher.play_source(
                    SourceSpec(
                        kind=fallback_kind,
                        path=fallback_path or "",
                        title="Fallback Testcard",
                        max_duration_sec=None,
                    ),
                    stop_flag=self._stop_event,
                )
                continue

            itype = item_info["type"]
            iid = item_info["id"]
            started = _utc_now()

            if itype == "graphic_cue" and item_info["cg_template_id"]:
                try:
                    payload = json.loads(item_info["payload"] or "{}")
                except json.JSONDecodeError:
                    payload = {}
                with db_session() as db:
                    tpl = db.get(CgTemplate, item_info["cg_template_id"])
                    if tpl:
                        tpl.is_visible = bool(payload.get("visible", True))
                        if "config" in payload and isinstance(payload["config"], dict):
                            tpl.config_json = json.dumps(payload["config"], ensure_ascii=False)
                native_cg_manager.sync_from_db()
                self._mark_item(iid, "played")
                continue

            if itype == "live_slot" and item_info["live_slot_id"]:
                self._play_live_override(item_info["live_slot_id"], reason="scheduled")
                self._mark_item(iid, "played")
                continue

            if itype == "relay" and item_info["relay_source_id"]:
                max_sec = (item_info["planned_duration_ms"] / 1000.0) if item_info["planned_duration_ms"] else None
                self._play_relay(item_info["relay_source_id"], reason="scheduled", max_duration_sec=max_sec)
                self._mark_item(iid, "played")
                continue

            if itype == "ad_block" and item_info["ad_block_id"]:
                self._play_ad_block(iid, item_info["ad_block_id"])
                self._mark_item(iid, "played")
                continue

            # Default: media playback
            with db_session() as db:
                asset = db.get(MediaAsset, item_info["asset_id"]) if item_info["asset_id"] else None
                if not asset or not asset.playback_path:
                    self._mark_item(iid, "error")
                    continue
                path = asset.playback_path
                if asset.source_type in ("local", "gdrive") and not os.path.exists(path):
                    asset.status = "missing"
                    self._mark_item(iid, "error")
                    continue
                asset.last_used_at = _utc_now()
                src_kind = "url" if asset.source_type == "url" else "file"
                title = item_info["title"] or asset.title
                dur_ms = asset.effective_duration_ms or item_info["planned_duration_ms"] or 0
                in_ms = asset.in_ms or 0
                out_ms = asset.out_ms

            state_hub.update(
                on_air_state=OnAirState.PLAYLIST.value,
                current_title=title,
                current_source=path,
                current_rundown_id=iid,
                started_at_ts=time.time(),
                expected_duration_ms=dur_ms,
            )
            rc = switcher.play_source(
                SourceSpec(kind=src_kind, path=path, title=title, in_ms=in_ms, out_ms=out_ms),
                stop_flag=self._stop_event,
            )
            self._log_as_run("program", title, path, started, rundown_item_id=iid, reason="ok" if rc == 0 else f"rc={rc}")
            self._mark_item(iid, "played" if rc == 0 or state_hub.skip_current_event.is_set() else "error")

    def _mark_item(self, item_id: int, status: str) -> None:
        with db_session() as db:
            row = db.get(RundownItem, item_id)
            if row:
                row.status = status


scheduler = PlayoutScheduler()
