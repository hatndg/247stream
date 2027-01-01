from __future__ import annotations

import threading
import time

from app.cg.native import native_cg_manager
from app.engine.compositor import compositor
from app.engine.switcher import SourceSpec, switcher
from app.mam.scanner import probe_media


def test_real_1080p25_compositor_with_cg_produces_hls(app_client):
    """End-to-end test: real FFmpeg slate -> GaplessSwitcher -> MasterCompositor (1080p25 + ASS CG) -> HLS .m3u8/.ts."""
    _client, settings = app_client
    native_cg_manager.sync_from_db()

    compositor.start()
    time.sleep(0.5)

    stop_flag = threading.Event()
    feeder = threading.Thread(
        target=switcher.play_source,
        args=(SourceSpec(kind="slate", title="Integration Test", max_duration_sec=8.0), stop_flag),
        daemon=True,
    )
    feeder.start()

    hls_m3u8 = settings.hls_dir / "master.m3u8"
    deadline = time.time() + 12.0
    ts_files = []
    while time.time() < deadline:
        if hls_m3u8.exists():
            ts_files = sorted(settings.hls_dir.glob("seg_*.ts"))
            if len(ts_files) >= 1 and ts_files[0].stat().st_size > 1024:
                break
        time.sleep(0.5)

    stop_flag.set()
    switcher.abort_current()
    feeder.join(timeout=3)
    compositor.stop()

    assert hls_m3u8.exists(), "HLS master.m3u8 was not generated"
    assert len(ts_files) >= 1, "No HLS .ts segment was produced"

    info = probe_media(str(ts_files[0]))
    assert info.width == 1920
    assert info.height == 1080
    assert info.codec_v == "h264"
    assert info.codec_a == "aac"
