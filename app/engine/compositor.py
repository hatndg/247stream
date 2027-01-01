from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from pathlib import Path

from sqlalchemy import select

from app.cg.native import native_cg_manager
from app.config import get_settings
from app.db.database import db_session, get_setting
from app.db.models import CgTemplate
from app.engine.state import state_hub

_FPS_RE = re.compile(r"fps=([\d.]+)")
_SPEED_RE = re.compile(r"speed=\s*([\d.]+)x")
_BITRATE_RE = re.compile(r"bitrate=\s*([\d.]+)kbits/s")


class MasterCompositor:
    """Single always-on Master 1080p25/30 FFmpeg Compositor.
    Reads gapless MPEG-TS from Switcher UDP loopback, overlays dynamic CG,
    and outputs to MediaMTX internal/master + local HLS preview."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._stop_event = threading.Event()
        self._restart_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, daemon=True, name="master-compositor")
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._kill_proc()
        state_hub.update(compositor_running=False, compositor_fps=0.0, compositor_speed=0.0, compositor_bitrate_kbps=0.0)

    def restart(self) -> None:
        self._restart_event.set()
        self._kill_proc()

    def _kill_proc(self) -> None:
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self._proc.kill()

    def build_command(self) -> list[str]:
        settings = get_settings()
        with db_session() as db:
            w = int(get_setting(db, "master_width", settings.master_width))
            h = int(get_setting(db, "master_height", settings.master_height))
            fps = int(get_setting(db, "master_fps", settings.master_fps))
            vbit = str(get_setting(db, "master_video_bitrate", settings.master_video_bitrate))
            abit = str(get_setting(db, "master_audio_bitrate", settings.master_audio_bitrate))
            preset = str(get_setting(db, "x264_preset", settings.x264_preset))
            threads = int(get_setting(db, "x264_threads", settings.x264_threads))
            mode = str(get_setting(db, "master_mode", settings.master_mode))
            overlay_rows = list(
                db.execute(
                    select(CgTemplate)
                    .where(
                        CgTemplate.is_visible.is_(True),
                        CgTemplate.cached_asset_path.is_not(None),
                    )
                    .order_by(CgTemplate.layer_index)
                )
                .scalars()
                .all()
            )

        state_hub.update(master_mode=mode)
        settings.hls_dir.mkdir(parents=True, exist_ok=True)
        hls_path = settings.hls_dir / "master.m3u8"
        seg_pattern = settings.hls_dir / "seg_%06d.ts"
        udp_in = f"udp://127.0.0.1:{settings.switcher_ts_port}?fifo_size=5000000&overrun_nonfatal=1&timeout=5000000"

        # Ensure ASS file exists before FFmpeg launches
        if not native_cg_manager.ass_path.exists():
            native_cg_manager.sync_from_db()

        cmd = [
            settings.ffmpeg_bin,
            "-hide_banner",
            "-loglevel", "warning",
            "-progress", "pipe:1",
            "-fflags", "+genpts+discardcorrupt",
            "-thread_queue_size", "1024",
            "-i", udp_in,
        ]

        valid_overlays = [
            r for r in overlay_rows if r.cached_asset_path and os.path.exists(r.cached_asset_path)
        ][:3]  # cap extra alpha inputs for Altare CPU headroom

        if mode == "passthrough":
            cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy"]
        else:
            for ov in valid_overlays:
                cmd += ["-stream_loop", "-1", "-i", str(ov.cached_asset_path)]

            ass_escaped = str(native_cg_manager.ass_path).replace("\\", "/").replace(":", "\\:")
            fonts_escaped = str(Path(settings.fonts_dir).resolve()).replace("\\", "/").replace(":", "\\:")
            filter_parts = [
                f"[0:v]fps={fps},scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p[base]"
            ]
            last_label = "base"
            for idx, ov in enumerate(valid_overlays, start=1):
                nxt = f"vov{idx}"
                if ov.width > 0 and ov.height > 0:
                    filter_parts.append(f"[{idx}:v]scale={ov.width}:{ov.height}[ovimg{idx}]")
                    src_lbl = f"ovimg{idx}"
                else:
                    src_lbl = f"{idx}:v"
                filter_parts.append(f"[{last_label}][{src_lbl}]overlay=x={ov.position_x}:y={ov.position_y}[{nxt}]")
                last_label = nxt

            filter_parts.append(
                f"[{last_label}]ass=filename='{ass_escaped}':fontsdir='{fonts_escaped}'[vout]"
            )
            cmd += [
                "-filter_complex", ";".join(filter_parts),
                "-map", "[vout]",
                "-map", "0:a:0?",
                "-c:v", "libx264",
                "-preset", preset,
                "-tune", "zerolatency",
                "-profile:v", "high",
                "-level", "4.1",
                "-b:v", vbit,
                "-maxrate", vbit,
                "-bufsize", "8000k",
                "-g", str(fps * 2),
                "-keyint_min", str(fps * 2),
                "-sc_threshold", "0",
                "-threads", str(threads),
                "-c:a", "aac",
                "-b:a", abit,
                "-ar", "48000",
                "-ac", "2",
            ]

        # Output tee: local HLS preview (+ optional MediaMTX internal/master bus with onfail=ignore)
        hls_opts = (
            f"[f=hls:hls_time=2:hls_list_size=6:hls_flags=delete_segments+append_list+omit_endlist:"
            f"hls_segment_filename={seg_pattern}]{hls_path}"
        )
        tee_targets = [hls_opts]
        if state_hub.snapshot.mediamtx_running:
            rtmp_target = f"[f=flv:flvflags=no_duration_filesize:onfail=ignore]{settings.master_rtmp_url}"
            tee_targets.append(rtmp_target)

        cmd += ["-f", "tee", "|".join(tee_targets)]
        return cmd

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            self._restart_event.clear()
            cmd = self.build_command()
            try:
                self._proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                )
                def _drain_stderr(pipe):
                    try:
                        for err_line in pipe:
                            txt = err_line.strip()
                            if txt:
                                print(f"[Compositor] {txt}")
                    except Exception:
                        pass
                if self._proc.stderr is not None:
                    threading.Thread(target=_drain_stderr, args=(self._proc.stderr,), daemon=True).start()
                state_hub.update(compositor_running=True)
                fps = 0.0
                speed = 0.0
                bitrate = 0.0
                assert self._proc.stdout is not None
                for line in self._proc.stdout:
                    if self._stop_event.is_set() or self._restart_event.is_set():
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
                    elif line.startswith("speed="):
                        val = line.split("=", 1)[1].replace("x", "").strip()
                        try:
                            speed = float(val)
                        except ValueError:
                            pass
                        state_hub.update(
                            compositor_fps=round(fps, 1),
                            compositor_speed=round(speed, 2),
                            compositor_bitrate_kbps=round(bitrate, 1),
                        )
            except Exception as exc:
                print(f"[Compositor] Error: {exc}")
            finally:
                self._kill_proc()
                state_hub.update(compositor_running=False)
            if not self._stop_event.is_set():
                time.sleep(0.5 if self._restart_event.is_set() else 2.0)


compositor = MasterCompositor()
