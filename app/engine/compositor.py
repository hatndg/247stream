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
        is_live = (
            state_hub.snapshot.on_air_state == "LIVE_OVERRIDE"
            or (state_hub.snapshot.on_air_state == "RELAY" and state_hub.snapshot.relay_use_live_logo)
        )
        with db_session() as db:
            w = int(get_setting(db, "master_width", settings.master_width))
            h = int(get_setting(db, "master_height", settings.master_height))
            fps = int(get_setting(db, "master_fps", settings.master_fps))
            vbit = str(get_setting(db, "master_video_bitrate", settings.master_video_bitrate))
            abit = str(get_setting(db, "master_audio_bitrate", settings.master_audio_bitrate))
            preset = str(get_setting(db, "x264_preset", settings.x264_preset))
            threads = int(get_setting(db, "x264_threads", settings.x264_threads))
            mode = str(get_setting(db, "master_mode", settings.master_mode))
            tz_name = str(get_setting(db, "timezone", settings.timezone))
            all_cg = list(
                db.execute(select(CgTemplate).order_by(CgTemplate.layer_index, CgTemplate.id)).scalars().all()
            )

        self._last_tz = tz_name
        state_hub.update(master_mode=mode)
        settings.hls_dir.mkdir(parents=True, exist_ok=True)
        hls_path = settings.hls_dir / "master.m3u8"
        seg_pattern = settings.hls_dir / "seg_%06d.ts"
        udp_in = f"udp://127.0.0.1:{settings.switcher_ts_port}?fifo_size=5000000&overrun_nonfatal=1&timeout=5000000"

        # Ensure ASS file exists before FFmpeg launches
        if not native_cg_manager.ass_path.exists():
            native_cg_manager.sync_from_db()

        def _parse_cfg(row: CgTemplate) -> dict:
            import json
            try:
                return json.loads(row.config_json or "{}")
            except Exception:
                return {}

        def _overlay_xy(anchor: str, px: int, py: int) -> tuple[str, str]:
            if anchor == "top_right":
                return f"W-w-{px}", f"{py}"
            if anchor == "bottom_left":
                return f"{px}", f"H-h-{py}"
            if anchor == "bottom_right":
                return f"W-w-{px}", f"H-h-{py}"
            return f"{px}", f"{py}"

        def _clock_xy(anchor: str, px: int, py: int) -> tuple[str, str]:
            if anchor == "top_right":
                return f"w-tw-{px}", f"{py}"
            if anchor == "bottom_left":
                return f"{px}", f"h-th-{py}"
            if anchor == "bottom_right":
                return f"w-tw-{px}", f"h-th-{py}"
            return f"{px}", f"{py}"

        # Smart Normal <-> Live channel logo selection
        has_live_logo = any(
            r.cg_type == "logo_live" and r.is_visible and r.cached_asset_path and os.path.exists(r.cached_asset_path)
            for r in all_cg
        )
        valid_overlays: list[CgTemplate] = []
        for r in all_cg:
            if r.cg_type == "clock":
                continue
            if not r.is_visible or not r.cached_asset_path or not os.path.exists(r.cached_asset_path):
                continue
            cfg = _parse_cfg(r)
            auto_sw = bool(cfg.get("auto_switch", True))
            if r.cg_type == "logo" and auto_sw and is_live and has_live_logo:
                continue
            if r.cg_type == "logo_live" and auto_sw and not is_live:
                continue
            valid_overlays.append(r)
        valid_overlays = valid_overlays[:3]  # cap extra alpha inputs for Altare CPU headroom

        clock_row = next((r for r in all_cg if r.cg_type == "clock" and r.is_visible), None)

        cmd = [
            settings.ffmpeg_bin,
            "-hide_banner",
            "-loglevel", "warning",
            "-progress", "pipe:1",
            "-fflags", "+genpts+discardcorrupt+igndts",
            "-thread_queue_size", "1024",
            "-i", udp_in,
        ]

        if mode == "passthrough":
            cmd += ["-map", "0:v:0", "-map", "0:a:0?", "-c", "copy"]
        else:
            for ov in valid_overlays:
                cmd += ["-stream_loop", "-1", "-i", str(ov.cached_asset_path)]

            ass_escaped = str(native_cg_manager.ass_path).replace("\\", "/").replace(":", "\\:")
            fonts_escaped = str(Path(settings.fonts_dir).resolve()).replace("\\", "/").replace(":", "\\:")
            filter_parts = [
                f"[0:v]fps={fps},scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p,setpts=N/({fps}*TB)[base]"
            ]
            last_label = "base"
            for idx, ov in enumerate(valid_overlays, start=1):
                cfg = _parse_cfg(ov)
                nxt = f"vov{idx}"
                src_chain: list[str] = []
                if ov.width > 0 and ov.height > 0:
                    src_chain.append(f"scale={ov.width}:{ov.height}")
                elif ov.width > 0:
                    src_chain.append(f"scale={ov.width}:-1")
                elif ov.height > 0:
                    src_chain.append(f"scale=-1:{ov.height}")

                opacity = float(cfg.get("opacity", 1.0))
                opacity = max(0.05, min(1.0, opacity))
                if opacity < 0.99:
                    src_chain.append(f"format=rgba,colorchannelmixer=aa={opacity:.2f}")

                if src_chain:
                    filter_parts.append(f"[{idx}:v]{','.join(src_chain)}[ovimg{idx}]")
                    src_lbl = f"ovimg{idx}"
                else:
                    src_lbl = f"{idx}:v"

                ox, oy = _overlay_xy(str(cfg.get("anchor", "custom")), ov.position_x, ov.position_y)
                filter_parts.append(f"[{last_label}][{src_lbl}]overlay=x={ox}:y={oy}[{nxt}]")
                last_label = nxt

            # Render ASS CG layers (ticker, lower-third, breaking news)
            filter_parts.append(
                f"[{last_label}]ass=filename='{ass_escaped}':fontsdir='{fonts_escaped}'[vass]"
            )
            last_label = "vass"

            # Render REAL-TIME ticking clock directly via FFmpeg drawtext (NEVER freezes!)
            if clock_row is not None:
                from app.cg.native import resolve_font_file
                ccfg = _parse_cfg(clock_row)
                raw_fmt = str(ccfg.get("format") or "%H:%M:%S")
                if ccfg.get("show_date"):
                    raw_fmt = "%d/%m %H:%M:%S"
                font_name = str(ccfg.get("font_name") or "Myriad Pro")
                font_file = resolve_font_file(font_name, Path(settings.fonts_dir))
                font_opt = (
                    f"fontfile='{font_file.replace(chr(92), '/').replace(':', chr(92) + ':')}'"
                    if font_file
                    else f"font='{font_name}'"
                )
                fs = max(10, int(ccfg.get("font_size") or 24))
                color = str(ccfg.get("color") or "#FFFFFF").replace("#", "0x")
                shad_alpha = max(0.0, min(1.0, float(ccfg.get("shadow_opacity", 0.75))))
                cx, cy = _clock_xy(str(ccfg.get("anchor", "bottom_left")), clock_row.position_x, clock_row.position_y)
                if raw_fmt == "%H:%M:%S":
                    text_opt = "text='%{localtime\\:%X}'"
                else:
                    clk_file = str(native_cg_manager.clock_text_path.resolve()).replace("\\", "/").replace(":", "\\:")
                    text_opt = f"textfile='{clk_file}':reload=1"
                filter_parts.append(
                    f"[{last_label}]drawtext={font_opt}:{text_opt}:"
                    f"fontsize={fs}:fontcolor={color}:"
                    f"shadowcolor=black@{shad_alpha:.2f}:shadowx=1:shadowy=1:"
                    f"x={cx}:y={cy}[vout]"
                )
                last_label = "vout"
            else:
                filter_parts.append(f"[{last_label}]null[vout]")

            # Rebuild monotonic audio timestamps so source swaps never produce backward AAC queues
            filter_parts.append("[0:a]aresample=48000,asetpts=N/SR/TB[aout]")

            cmd += [
                "-filter_complex", ";".join(filter_parts),
                "-map", "[vout]",
                "-map", "[aout]",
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
                proc_env = os.environ.copy()
                proc_env["TZ"] = getattr(self, "_last_tz", get_settings().timezone)
                proc_env["LC_TIME"] = "C"
                self._proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    env=proc_env,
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
