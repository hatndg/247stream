from __future__ import annotations

import subprocess
import threading
import time
from dataclasses import dataclass

from sqlalchemy import select

from app.auth.security import decrypt_secret
from app.config import get_settings
from app.db.database import db_session
from app.db.models import Destination
from app.engine.state import state_hub


@dataclass
class _DestWorker:
    dest_id: int
    thread: threading.Thread
    stop_event: threading.Event
    proc: subprocess.Popen | None = None
    started_at: float = 0.0
    reconnects: int = 0


def build_destination_url(url: str, stream_key: str, protocol: str) -> str:
    clean_url = (url or "").strip().rstrip("/")
    clean_key = (stream_key or "").strip()
    if protocol == "srt" or not clean_key:
        return clean_url
    if clean_url.endswith(clean_key):
        return clean_url
    return f"{clean_url}/{clean_key}"


class FanoutManager:
    """Supervises independent pass-through (-c copy) output workers for each Destination."""

    def __init__(self) -> None:
        self._workers: dict[int, _DestWorker] = {}
        self._lock = threading.Lock()
        self._stop_all = threading.Event()
        self._sync_thread: threading.Thread | None = None

    def start(self) -> None:
        self._stop_all.clear()
        if not self._sync_thread or not self._sync_thread.is_alive():
            self._sync_thread = threading.Thread(target=self._sync_loop, daemon=True, name="fanout-sync")
            self._sync_thread.start()

    def stop(self) -> None:
        self._stop_all.set()
        with self._lock:
            for w in list(self._workers.values()):
                w.stop_event.set()
                if w.proc and w.proc.poll() is None:
                    w.proc.terminate()
            self._workers.clear()

    def restart_destination(self, dest_id: int) -> None:
        self._stop_worker(dest_id)
        with db_session() as db:
            d = db.get(Destination, dest_id)
            if d and d.enabled:
                self._ensure_worker(d.id)

    def _stop_worker(self, dest_id: int) -> None:
        with self._lock:
            w = self._workers.pop(dest_id, None)
        if w:
            w.stop_event.set()
            if w.proc and w.proc.poll() is None:
                w.proc.terminate()
                try:
                    w.proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    w.proc.kill()
        with db_session() as db:
            d = db.get(Destination, dest_id)
            if d and not d.enabled:
                d.status = "stopped"
                d.uptime_sec = 0
                d.bitrate_kbps = 0.0
                d.fps = 0.0

    def _ensure_worker(self, dest_id: int) -> None:
        with self._lock:
            existing = self._workers.get(dest_id)
            if existing and existing.thread.is_alive():
                return
            stop_ev = threading.Event()
            t = threading.Thread(
                target=self._worker_loop, args=(dest_id, stop_ev), daemon=True, name=f"fanout-{dest_id}"
            )
            worker = _DestWorker(dest_id=dest_id, thread=t, stop_event=stop_ev)
            self._workers[dest_id] = worker
            t.start()

    def _sync_loop(self) -> None:
        while not self._stop_all.is_set():
            try:
                with db_session() as db:
                    all_dests = db.execute(select(Destination)).scalars().all()
                    enabled_ids = {d.id for d in all_dests if d.enabled}
                    summary = [
                        {
                            "id": d.id,
                            "name": d.name,
                            "platform": d.platform,
                            "protocol": d.protocol,
                            "enabled": d.enabled,
                            "status": d.status,
                            "reconnect_count": d.reconnect_count,
                            "bitrate_kbps": d.bitrate_kbps,
                            "fps": d.fps,
                            "uptime_sec": d.uptime_sec,
                            "last_error": d.last_error,
                        }
                        for d in all_dests
                    ]

                state_hub.update(destinations=summary)

                for did in list(self._workers.keys()):
                    if did not in enabled_ids:
                        self._stop_worker(did)
                for did in enabled_ids:
                    self._ensure_worker(did)
            except Exception as exc:
                print(f"[Fanout] Sync error: {exc}")
            self._stop_all.wait(2.0)

    def _worker_loop(self, dest_id: int, stop_ev: threading.Event) -> None:
        settings = get_settings()
        backoff = 1.0
        reconnects = 0

        while not stop_ev.is_set() and not self._stop_all.is_set():
            with db_session() as db:
                d = db.get(Destination, dest_id)
                if not d or not d.enabled:
                    break
                target_url = build_destination_url(d.url, decrypt_secret(d.stream_key_enc), d.protocol)
                protocol = d.protocol
                d.status = "connecting" if reconnects == 0 else "reconnecting"
                d.reconnect_count = reconnects

            # Pull from MediaMTX Master Bus ONLY when internal/master is actually published;
            # otherwise seamlessly fall back to local HLS playlist (prevents RTMP I/O error).
            from app.engine.mediamtx_client import is_master_published
            hls_manifest = settings.hls_dir / "master.m3u8"
            use_rtmp = is_master_published()
            if use_rtmp:
                input_url = settings.master_rtmp_url
            elif hls_manifest.exists():
                input_url = str(hls_manifest)
            else:
                with db_session() as db:
                    d = db.get(Destination, dest_id)
                    if d:
                        d.status = "connecting"
                        d.last_error = "Đang chờ Master xuất hình..."
                stop_ev.wait(1.5)
                continue

            cmd = [
                settings.ffmpeg_bin,
                "-hide_banner",
                "-loglevel", "error",
                "-progress", "pipe:1",
                "-fflags", "+genpts+discardcorrupt",
            ]
            if not use_rtmp:
                cmd += ["-re"]
            cmd += [
                "-i", input_url,
                "-c", "copy",
            ]
            if protocol == "srt":
                cmd += ["-f", "mpegts", target_url]
            else:
                cmd += ["-f", "flv", "-flvflags", "no_duration_filesize", target_url]

            started_at = time.time()
            try:
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1
                )
                with self._lock:
                    w = self._workers.get(dest_id)
                    if w:
                        w.proc = proc
                        w.started_at = started_at

                with db_session() as db:
                    d = db.get(Destination, dest_id)
                    if d:
                        d.status = "live"
                        d.last_error = None

                fps = 0.0
                bitrate = 0.0
                assert proc.stdout is not None
                for line in proc.stdout:
                    if stop_ev.is_set() or self._stop_all.is_set():
                        break
                    line = line.strip()
                    if line.startswith("fps="):
                        try:
                            fps = float(line.split("=", 1)[1])
                        except ValueError:
                            pass
                    elif line.startswith("bitrate="):
                        val = line.split("=", 1)[1].replace("kbits/s", "").strip()
                        try:
                            bitrate = float(val)
                        except ValueError:
                            pass
                    elif line.startswith("progress="):
                        with db_session() as db:
                            d = db.get(Destination, dest_id)
                            if d:
                                d.fps = round(fps, 1)
                                d.bitrate_kbps = round(bitrate, 1)
                                d.uptime_sec = int(time.time() - started_at)
                                d.status = "live"
                        backoff = 1.0  # healthy stream resets backoff

                if proc.poll() is None:
                    proc.terminate()
                err_text = (proc.stderr.read() if proc.stderr else "").strip()[:300]
                if not stop_ev.is_set() and not self._stop_all.is_set():
                    reconnects += 1
                    with db_session() as db:
                        d = db.get(Destination, dest_id)
                        if d:
                            d.status = "reconnecting"
                            d.reconnect_count = reconnects
                            d.last_error = err_text or f"Exited with code {proc.returncode}"
            except Exception as exc:
                reconnects += 1
                with db_session() as db:
                    d = db.get(Destination, dest_id)
                    if d:
                        d.status = "error"
                        d.last_error = str(exc)[:300]

            if not stop_ev.is_set() and not self._stop_all.is_set():
                stop_ev.wait(backoff)
                backoff = min(30.0, backoff * 2)


fanout_manager = FanoutManager()
