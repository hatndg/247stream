from __future__ import annotations

import subprocess
import time
from pathlib import Path

from tests.conftest import login_as


def test_mam_upload_with_auto_normalize_commits_before_thread(app_client, tmp_path: Path):
    client, _settings = app_client
    login_as(client, "admin", "Admin@123")

    sample = tmp_path / "sample.mp4"
    subprocess.run(
        [
            "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-f", "lavfi", "-i", "color=c=blue:s=320x180:r=25:d=1",
            "-f", "lavfi", "-i", "sine=frequency=440:d=1",
            "-c:v", "libx264", "-preset", "ultrafast",
            "-c:a", "aac",
            str(sample),
        ],
        check=True,
    )

    with sample.open("rb") as f:
        res = client.post(
            "/api/mam/upload",
            data={"title": "Test Clip", "category": "program", "auto_normalize": "true"},
            files={"file": ("sample.mp4", f, "video/mp4")},
        )
    assert res.status_code == 200, res.text
    asset_id = res.json()["id"]

    # Wait for background normalize_asset thread to complete
    deadline = time.time() + 15.0
    final = None
    while time.time() < deadline:
        assets = client.get("/api/mam/assets").json()["assets"]
        final = next((a for a in assets if a["id"] == asset_id), None)
        if final and final["status"] in ("ready", "error"):
            break
        time.sleep(0.3)

    assert final is not None
    assert final["status"] == "ready", f"Normalize failed: {final.get('error_message')}"
    assert final["normalized_path"] and Path(final["normalized_path"]).exists()
