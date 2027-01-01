#!/usr/bin/env python3
"""Pure-Python launcher for 247stream Broadcast Playout (no Docker required).

Usage:
    python run.py

Automatically loads .env (if present), ensures required directories exist,
verifies ffmpeg/ffprobe availability, and launches uvicorn hosting FastAPI,
MediaMTX supervisor, Master Compositor, Etere Scheduler, CG Engine,
Multi-Destination Fan-out workers, and System Watchdog.
"""
from __future__ import annotations

import shutil
import sys
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.config import get_settings


def _preflight() -> None:
    settings = get_settings()
    settings.ensure_dirs()
    for tool in (settings.ffmpeg_bin, settings.ffprobe_bin):
        if not shutil.which(tool):
            print(
                f"[WARN] '{tool}' not found in PATH. Install ffmpeg on this machine "
                f"or set FFMPEG_BIN/FFPROBE_BIN in .env for live encoding.",
                file=sys.stderr,
            )


def main() -> None:
    settings = get_settings()
    _preflight()
    print(
        f"Starting 247stream Broadcast Playout v2.0 (Pure Python) on "
        f"http://{settings.host}:{settings.http_port} "
        f"(RTMP :{settings.rtmp_port}, SRT :{settings.srt_port})"
    )
    uvicorn.run(
        "app.main:app",
        host=settings.host,
        port=settings.http_port,
        log_level="info",
        proxy_headers=True,
    )


if __name__ == "__main__":
    main()
