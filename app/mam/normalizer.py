from __future__ import annotations

import os
import subprocess
from pathlib import Path

from app.config import get_settings
from app.db.database import db_session, get_setting
from app.db.models import MediaAsset
from app.mam.scanner import probe_media


def normalize_asset(asset_id: int) -> str:
    """Normalize a local MediaAsset to the master MPEG-TS mezzanine profile to minimize playout CPU."""
    settings = get_settings()
    with db_session() as db:
        asset = db.get(MediaAsset, asset_id)
        if not asset or not asset.local_path or not os.path.exists(asset.local_path):
            raise FileNotFoundError(f"Asset {asset_id} has no local file to normalize")
        w = int(get_setting(db, "master_width", settings.master_width))
        h = int(get_setting(db, "master_height", settings.master_height))
        fps = int(get_setting(db, "master_fps", settings.master_fps))
        vbit = str(get_setting(db, "master_video_bitrate", settings.master_video_bitrate))
        abit = str(get_setting(db, "master_audio_bitrate", settings.master_audio_bitrate))
        src = asset.local_path
        in_ms = asset.in_ms or 0
        out_ms = asset.out_ms
        asset.status = "normalizing"

    out_path = settings.normalized_dir / f"asset_{asset_id}.ts"
    tmp_path = settings.normalized_dir / f"asset_{asset_id}.tmp.ts"

    cmd = [settings.ffmpeg_bin, "-y", "-hide_banner", "-loglevel", "error"]
    if in_ms > 0:
        cmd += ["-ss", f"{in_ms / 1000:.3f}"]
    cmd += ["-i", src]
    if out_ms and out_ms > in_ms:
        cmd += ["-t", f"{(out_ms - in_ms) / 1000:.3f}"]

    vf = (
        f"fps={fps},"
        f"scale={w}:{h}:force_original_aspect_ratio=decrease,"
        f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,format=yuv420p"
    )
    cmd += [
        "-vf", vf,
        "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "high",
        "-b:v", vbit, "-maxrate", vbit, "-bufsize", "8000k",
        "-g", str(fps * 2), "-keyint_min", str(fps * 2), "-sc_threshold", "0",
        "-c:a", "aac", "-b:a", abit, "-ar", "48000", "-ac", "2",
        "-f", "mpegts",
        str(tmp_path),
    ]

    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if res.returncode != 0:
            raise RuntimeError(res.stderr.strip()[:400])
        os.replace(tmp_path, out_path)
        info = probe_media(str(out_path))
        with db_session() as db:
            asset = db.get(MediaAsset, asset_id)
            if asset:
                asset.normalized_path = str(out_path)
                asset.status = "ready"
                asset.error_message = None
                if info.duration_ms:
                    asset.duration_ms = info.duration_ms
                asset.width = info.width
                asset.height = info.height
                asset.fps = info.fps
                asset.codec_v = info.codec_v
                asset.codec_a = info.codec_a
        return str(out_path)
    except Exception as exc:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        with db_session() as db:
            asset = db.get(MediaAsset, asset_id)
            if asset:
                asset.status = "error"
                asset.error_message = str(exc)[:400]
        raise
