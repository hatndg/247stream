from __future__ import annotations

import asyncio
import threading
import time
from dataclasses import asdict, dataclass, field
from enum import Enum
from typing import Any


class OnAirState(str, Enum):
    SLATE_FILLER = "SLATE_FILLER"
    PLAYLIST = "PLAYLIST"
    AD_BREAK = "AD_BREAK"
    LIVE_OVERRIDE = "LIVE_OVERRIDE"
    RELAY = "RELAY"


@dataclass
class EngineSnapshot:
    on_air_state: str = OnAirState.SLATE_FILLER.value
    current_title: str = "Slate / Chờ phát sóng"
    current_source: str = ""
    current_rundown_id: int | None = None
    current_live_slot_id: int | None = None
    current_relay_id: int | None = None
    relay_use_live_logo: bool = False
    current_ad_block_id: int | None = None
    current_scte35_id: int | None = None
    started_at_ts: float = field(default_factory=time.time)
    expected_duration_ms: int = 0
    compositor_running: bool = False
    compositor_fps: float = 0.0
    compositor_speed: float = 0.0
    compositor_bitrate_kbps: float = 0.0
    master_mode: str = "compositor"
    cpu_percent: float = 0.0
    ram_percent: float = 0.0
    ram_used_mb: float = 0.0
    disk_used_gb: float = 0.0
    disk_quota_gb: float = 32.0
    cpu_alert: str = "ok"  # ok | warn | crit
    mediamtx_running: bool = False
    live_slots_online: list[int] = field(default_factory=list)
    active_cg_ids: list[int] = field(default_factory=list)
    destinations: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


class BroadcastStateHub:
    """Thread-safe state store and WebSocket fan-out event bus."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.snapshot = EngineSnapshot()
        self._subscribers: set[asyncio.Queue] = set()
        self._loop: asyncio.AbstractEventLoop | None = None
        self.manual_return_event = threading.Event()
        self.skip_current_event = threading.Event()
        self.live_cut_request: dict[str, Any] | None = None
        self.relay_cut_request: dict[str, Any] | None = None

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def update(self, **kwargs: Any) -> None:
        with self._lock:
            for k, v in kwargs.items():
                if hasattr(self.snapshot, k):
                    setattr(self.snapshot, k, v)
        self.broadcast_now("state", self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        with self._lock:
            data = asdict(self.snapshot)
            data["elapsed_sec"] = max(0.0, round(time.time() - self.snapshot.started_at_ts, 1))
            return data

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=32)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subscribers.discard(q)

    def broadcast_now(self, event_type: str, payload: Any) -> None:
        if not self._loop or not self._subscribers:
            return
        msg = {"type": event_type, "data": payload, "ts": time.time()}

        def _push():
            for q in list(self._subscribers):
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                try:
                    q.put_nowait(msg)
                except asyncio.QueueFull:
                    pass

        try:
            self._loop.call_soon_threadsafe(_push)
        except RuntimeError:
            pass

    def request_live_cut(self, slot_id: int, reason: str = "manual") -> None:
        with self._lock:
            self.live_cut_request = {"slot_id": slot_id, "reason": reason, "ts": time.time()}
            self.relay_cut_request = None
            self.skip_current_event.set()
            self.manual_return_event.clear()

    def pop_live_cut(self) -> dict[str, Any] | None:
        with self._lock:
            req = self.live_cut_request
            self.live_cut_request = None
            return req

    def request_relay_cut(self, relay_id: int, reason: str = "manual") -> None:
        with self._lock:
            self.relay_cut_request = {"relay_id": relay_id, "reason": reason, "ts": time.time()}
            self.live_cut_request = None
            self.skip_current_event.set()
            self.manual_return_event.clear()

    def pop_relay_cut(self) -> dict[str, Any] | None:
        with self._lock:
            req = self.relay_cut_request
            self.relay_cut_request = None
            return req

    def request_return_to_auto(self) -> None:
        self.manual_return_event.set()

    def request_skip_current(self) -> None:
        self.skip_current_event.set()


state_hub = BroadcastStateHub()
