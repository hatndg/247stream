from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass

from app.config import get_settings


@dataclass
class MediaInfo:
    duration_ms: int = 0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    codec_v: str = ""
    codec_a: str = ""
    file_size: int = 0


def _parse_fps(rate_str: str | None) -> float:
    if not rate_str or rate_str == "0/0":
        return 0.0
    try:
        if "/" in rate_str:
            num, den = rate_str.split("/", 1)
            den_f = float(den)
            return round(float(num) / den_f, 3) if den_f else 0.0
        return round(float(rate_str), 3)
    except ValueError:
        return 0.0


def probe_media(path: str, timeout: int = 20) -> MediaInfo:
    """Run ffprobe on a local file or stream URL and extract broadcast metadata."""
    settings = get_settings()
    cmd = [
        settings.ffprobe_bin,
        "-v", "error",
        "-print_format", "json",
        "-show_format",
        "-show_streams",
        path,
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, check=False)
    if res.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {res.stderr.strip()[:300]}")

    data = json.loads(res.stdout or "{}")
    fmt = data.get("format", {})
    streams = data.get("streams", [])

    info = MediaInfo()
    try:
        if fmt.get("duration"):
            info.duration_ms = int(float(fmt["duration"]) * 1000)
    except (ValueError, TypeError):
        pass
    try:
        if fmt.get("size"):
            info.file_size = int(fmt["size"])
    except (ValueError, TypeError):
        pass

    for st in streams:
        ct = st.get("codec_type")
        if ct == "video" and not info.codec_v:
            info.codec_v = str(st.get("codec_name") or "")
            info.width = int(st.get("width") or 0)
            info.height = int(st.get("height") or 0)
            info.fps = _parse_fps(st.get("avg_frame_rate") or st.get("r_frame_rate"))
        elif ct == "audio" and not info.codec_a:
            info.codec_a = str(st.get("codec_name") or "")

    return info
