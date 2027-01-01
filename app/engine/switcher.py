from __future__ import annotations

import os
import socket
import subprocess
import threading
import time
from dataclasses import dataclass

from app.config import get_settings
from app.db.database import db_session, get_setting


@dataclass
class SourceSpec:
    kind: str  # slate | file | url | live | relay
    path: str = ""
    title: str = "Slate"
    in_ms: int = 0
    out_ms: int | None = None
    max_duration_sec: float | None = None
    user_agent: str = ""
    referer: str = ""
    has_audio: bool = True


class GaplessSwitcher:
    """Continuously streams normalized MPEG-TS packets into the Master Compositor's UDP input.
    Swapping SourceSpec kills only the feeder FFmpeg child while keeping Master & all destinations alive."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._abort_source = threading.Event()
        self._lock = threading.Lock()

    def abort_current(self) -> None:
        self._abort_source.set()
        with self._lock:
            if self._proc and self._proc.poll() is None:
                self._proc.terminate()
                try:
                    self._proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self._proc.kill()

    def _build_feeder_cmd(self, spec: SourceSpec) -> list[str]:
        settings = get_settings()
        with db_session() as db:
            w = int(get_setting(db, "master_width", settings.master_width))
            h = int(get_setting(db, "master_height", settings.master_height))
            fps = int(get_setting(db, "master_fps", settings.master_fps))
            vbit = str(get_setting(db, "master_video_bitrate", settings.master_video_bitrate))
            abit = str(get_setting(db, "master_audio_bitrate", settings.master_audio_bitrate))
            channel_name = str(get_setting(db, "channel_name", "247TV Live"))
            slate_title = str(get_setting(db, "slate_title", "247TV LIVE"))
            slate_sub = str(get_setting(db, "slate_subtitle", "Automated Playout 24/7"))
            fallback_mode = str(get_setting(db, "fallback_mode", "testcard"))
            testcard_tone = bool(get_setting(db, "testcard_tone", False))
            testcard_title = str(get_setting(db, "testcard_title", "") or "").strip() or channel_name
            testcard_subtitle = str(get_setting(db, "testcard_subtitle", "") or "").strip() or slate_title
            testcard_badge_raw = str(
                get_setting(db, "testcard_badge", "TEST CARD  •  {w}x{h}p{fps}  •  NO PROGRAM") or ""
            ).strip()

        def _esc_dt(val: str) -> str:
            return (
                val.replace("\\", "\\\\")
                .replace(":", "\\:")
                .replace("'", "")
                .replace("%", "\\%")
            )

        cmd = [settings.ffmpeg_bin, "-hide_banner", "-loglevel", "error"]
        # Use -re only for local files/slate; live RTMP/RTSP/HLS relay streams arrive in real time
        if spec.kind not in ("live", "relay"):
            cmd.append("-re")

        if spec.kind == "slate" or not spec.path:
            safe_t = _esc_dt(slate_title)
            safe_s = _esc_dt(slate_sub)

            if fallback_mode == "slate":
                cmd += [
                    "-f", "lavfi", "-i", f"color=c=0x0f172a:s={w}x{h}:r={fps}",
                    "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000",
                ]
                vf = (
                    f"drawtext=text='{safe_t}':fontcolor=white:fontsize=54:x=(w-text_w)/2:y=(h-text_h)/2-30,"
                    f"drawtext=text='{safe_s}':fontcolor=0x94a3b8:fontsize=28:x=(w-text_w)/2:y=(h-text_h)/2+40"
                )
            else:
                # Default: Broadcast SMPTE HD Color Bars Testcard
                cmd += ["-f", "lavfi", "-i", f"smptehdbars=size={w}x{h}:rate={fps}"]
                if testcard_tone:
                    cmd += [
                        "-f", "lavfi",
                        "-i", "sine=frequency=1000:sample_rate=48000",
                    ]
                else:
                    cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]

                box_w = int(w * 0.56)
                box_h = int(h * 0.28)
                box_x = (w - box_w) // 2
                box_y = (h - box_h) // 2
                f_lg = max(32, int(h * 0.052))
                f_md = max(20, int(h * 0.028))
                f_sm = max(16, int(h * 0.022))

                rendered_badge = (
                    testcard_badge_raw
                    .replace("{w}", str(w))
                    .replace("{h}", str(h))
                    .replace("{fps}", str(fps))
                    .replace("{channel}", channel_name)
                )
                safe_tc_title = _esc_dt(testcard_title)
                safe_tc_sub = _esc_dt(testcard_subtitle)
                safe_tc_badge = _esc_dt(rendered_badge)

                vf_parts = [
                    f"drawbox=x={box_x}:y={box_y}:w={box_w}:h={box_h}:color=0x0f172a@0.86:t=fill",
                    f"drawbox=x={box_x}:y={box_y}:w={box_w}:h=6:color=0xdc2626@1.0:t=fill",
                    f"drawtext=text='{safe_tc_title}':fontcolor=white:fontsize={f_lg}:x=(w-text_w)/2:y={box_y + int(box_h * 0.22)}",
                    f"drawtext=text='{safe_tc_sub}':fontcolor=0xe2e8f0:fontsize={f_md}:x=(w-text_w)/2:y={box_y + int(box_h * 0.52)}",
                ]
                if safe_tc_badge:
                    vf_parts.append(
                        f"drawtext=text='{safe_tc_badge}':fontcolor=0xfbbf24:fontsize={f_sm}:x=(w-text_w)/2:y={box_y + int(box_h * 0.76)}"
                    )
                vf = ",".join(vf_parts)

            cmd += ["-vf", vf]
            if testcard_tone and fallback_mode != "slate":
                cmd += ["-af", "volume=0.1,pan=stereo|c0=c0|c1=c0"]
            if spec.max_duration_sec:
                cmd += ["-t", f"{spec.max_duration_sec:.2f}"]
        else:
            low_path = spec.path.lower()
            if spec.in_ms and spec.in_ms > 0 and spec.kind == "file":
                cmd += ["-ss", f"{spec.in_ms / 1000:.3f}"]
            if spec.kind in ("url", "live", "relay"):
                cmd += ["-fflags", "+genpts+discardcorrupt"]
                if low_path.startswith("rtsp://"):
                    cmd += ["-rtsp_transport", "tcp", "-timeout", "5000000"]
                elif low_path.startswith(("rtmp://", "rtmps://")):
                    cmd += ["-rw_timeout", "5000000"]
                elif low_path.startswith(("http://", "https://")):
                    cmd += [
                        "-reconnect", "1",
                        "-reconnect_streamed", "1",
                        "-reconnect_delay_max", "5",
                        "-rw_timeout", "8000000",
                    ]
                    if spec.user_agent:
                        cmd += ["-user_agent", spec.user_agent]
                    if spec.referer:
                        cmd += ["-headers", f"Referer: {spec.referer}\r\n"]
            cmd += ["-i", spec.path]
            if not spec.has_audio:
                cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=48000"]
                cmd += ["-map", "0:v:0", "-map", "1:a:0", "-shortest"]
            if spec.out_ms and spec.out_ms > spec.in_ms and spec.kind == "file":
                cmd += ["-t", f"{(spec.out_ms - spec.in_ms) / 1000:.3f}"]
            elif spec.max_duration_sec:
                cmd += ["-t", f"{spec.max_duration_sec:.2f}"]
            vf = (
                f"fps={fps},scale={w}:{h}:force_original_aspect_ratio=decrease,"
                f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
            )
            cmd += ["-vf", vf]

        cmd += [
            "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
            "-b:v", vbit, "-maxrate", vbit, "-bufsize", "4000k",
            "-g", str(fps), "-sc_threshold", "0", "-threads", "1",
            "-c:a", "aac", "-b:a", abit, "-ar", "48000", "-ac", "2",
            "-f", "mpegts",
            "-mpegts_flags", "+resend_headers+initial_discontinuity",
            "pipe:1",
        ]
        return cmd

    def play_source(self, spec: SourceSpec, stop_flag: threading.Event | None = None) -> int:
        """Stream one source to Master Compositor UDP socket until EOF, abort, or stop_flag."""
        settings = get_settings()
        target = ("127.0.0.1", settings.switcher_ts_port)
        self._abort_source.clear()
        cmd = self._build_feeder_cmd(spec)

        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except Exception as exc:
            print(f"[Switcher] Failed to spawn feeder for {spec.title}: {exc}")
            return -1

        with self._lock:
            self._proc = proc

        assert proc.stdout is not None
        try:
            while not self._abort_source.is_set():
                if stop_flag and stop_flag.is_set():
                    break
                chunk = proc.stdout.read(188 * 7)  # exact MPEG-TS UDP payload (1316 bytes)
                if not chunk:
                    break
                try:
                    self._sock.sendto(chunk, target)
                except OSError:
                    pass
        finally:
            with self._lock:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                self._proc = None

        return proc.returncode or 0


switcher = GaplessSwitcher()
