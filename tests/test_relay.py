from __future__ import annotations

from app.db.database import db_session
from app.db.models import CgTemplate
from app.engine.compositor import compositor
from app.engine.state import state_hub
from app.engine.switcher import GaplessSwitcher, SourceSpec
from app.relay.routes import detect_protocol
from tests.conftest import login_as


def test_detect_protocol():
    assert detect_protocol("https://cdn.example.com/live/index.m3u8") == "hls"
    assert detect_protocol("rtsp://cam.local:554/stream1") == "rtsp"
    assert detect_protocol("rtmp://live.example.com/app/key") == "rtmp"
    assert detect_protocol("rtmps://live.example.com:443/app/key") == "rtmps"
    assert detect_protocol("srt://ingest.example.com:9000?mode=caller") == "srt"


def test_switcher_relay_flags_for_hls_rtsp_and_no_audio():
    sw = GaplessSwitcher()

    hls_cmd = sw._build_feeder_cmd(
        SourceSpec(
            kind="relay",
            path="https://cdn.example.com/channel.m3u8",
            title="HLS Relay",
            user_agent="CustomAgent/1.0",
            referer="https://example.com/",
        )
    )
    assert "-re" not in hls_cmd
    assert "-reconnect" in hls_cmd and "-reconnect_streamed" in hls_cmd
    assert "CustomAgent/1.0" in hls_cmd
    assert "Referer: https://example.com/\r\n" in hls_cmd

    rtsp_cmd = sw._build_feeder_cmd(
        SourceSpec(kind="relay", path="rtsp://cam.local:554/h264", title="RTSP Cam", has_audio=False)
    )
    assert "-rtsp_transport" in rtsp_cmd and "tcp" in rtsp_cmd
    assert "-timeout" in rtsp_cmd
    assert "anullsrc=channel_layout=stereo:sample_rate=48000" in rtsp_cmd


def test_relay_api_crud_air_and_live_logo_branding(app_client, tmp_path):
    client, _ = app_client
    login_as(client, "admin", "Admin@123")

    r = client.post(
        "/api/relay/sources",
        json={
            "name": "VTV1 Relay",
            "source_url": "https://cdn.example.com/vtv1.m3u8",
            "user_agent": "247TV/2.0",
            "use_live_logo": True,
            "auto_reconnect": True,
        },
    )
    assert r.status_code == 200, r.text
    relay = r.json()
    assert relay["protocol"] == "hls"

    # Schedule relay in rundown
    rd = client.post("/api/rundown", json={"item_type": "relay", "relay_source_id": relay["id"]})
    assert rd.status_code == 200, rd.text
    assert rd.json()["title"] == "VTV1 Relay"

    # Start relay on air sets request
    air = client.post(f"/api/relay/sources/{relay['id']}/air")
    assert air.status_code == 200
    req = state_hub.pop_relay_cut()
    assert req is not None and req["relay_id"] == relay["id"]

    # Verify compositor keeps Logo LIVE branding on top during RELAY with use_live_logo=True
    normal_png = tmp_path / "norm.png"
    live_png = tmp_path / "live.png"
    normal_png.write_bytes(b"p1")
    live_png.write_bytes(b"p2")
    with db_session() as db:
        db.query(CgTemplate).filter(CgTemplate.cg_type == "logo").first().cached_asset_path = str(normal_png)
        db.query(CgTemplate).filter(CgTemplate.cg_type == "logo_live").first().cached_asset_path = str(live_png)

    state_hub.update(on_air_state="RELAY", relay_use_live_logo=True)
    cmd_live = compositor.build_command()
    assert str(live_png) in cmd_live and str(normal_png) not in cmd_live

    state_hub.update(on_air_state="RELAY", relay_use_live_logo=False)
    cmd_norm = compositor.build_command()
    assert str(normal_png) in cmd_norm and str(live_png) not in cmd_norm

    state_hub.update(on_air_state="SLATE_FILLER", relay_use_live_logo=False)
