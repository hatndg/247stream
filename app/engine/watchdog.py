from __future__ import annotations

import threading
from pathlib import Path

import psutil

from app.config import get_settings
from app.engine.state import state_hub
from app.mam.gdrive import get_dir_size_bytes


class SystemWatchdog:
    """Monitors CPU, RAM, disk quota, and Master Compositor speed for Altare 125% CPU safety."""

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="system-watchdog")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()

    def _run_loop(self) -> None:
        settings = get_settings()
        psutil.cpu_percent(interval=None)  # prime counter
        while not self._stop_event.is_set():
            try:
                cpu = psutil.cpu_percent(interval=None)
                mem = psutil.virtual_memory()
                used_bytes = get_dir_size_bytes(Path(settings.media_dir)) + get_dir_size_bytes(settings.normalized_dir)
                used_gb = round(used_bytes / (1024**3), 2)

                warnings: list[str] = []
                alert = "ok"
                if cpu >= settings.cpu_crit_percent:
                    alert = "crit"
                    warnings.append(f"CPU quá tải ({cpu:.0f}%). Khuyến nghị chuyển về 720p25 hoặc Passthrough.")
                elif cpu >= settings.cpu_warn_percent:
                    alert = "warn"
                    warnings.append(f"CPU cao ({cpu:.0f}%). Theo dõi tốc độ encode.")

                snap = state_hub.snapshot
                if snap.compositor_running and 0 < snap.compositor_speed < 0.92:
                    if alert == "ok":
                        alert = "warn"
                    warnings.append(
                        f"Tốc độ encode chậm ({snap.compositor_speed:.2f}x < 1.0x) — có nguy cơ giật hình."
                    )

                if used_gb >= settings.disk_quota_gb * 0.9:
                    warnings.append(f"Dung lượng đĩa gần đầy ({used_gb}/{settings.disk_quota_gb} GB).")

                state_hub.update(
                    cpu_percent=round(cpu, 1),
                    ram_percent=round(mem.percent, 1),
                    ram_used_mb=round(mem.used / (1024**2), 0),
                    disk_used_gb=used_gb,
                    disk_quota_gb=settings.disk_quota_gb,
                    cpu_alert=alert,
                    warnings=warnings,
                )
            except Exception:
                pass
            self._stop_event.wait(2.5)


watchdog = SystemWatchdog()
