from __future__ import annotations

from app.engine.fanout import build_destination_url
from app.engine.mediamtx_client import render_mediamtx_config
from tests.conftest import login_as


def test_destination_url_builder():
    assert build_destination_url("rtmps://a.rtmp.youtube.com/live2", "abcd-1234", "rtmps") == "rtmps://a.rtmp.youtube.com/live2/abcd-1234"
    assert build_destination_url("rtmp://live.twitch.tv/app/", "live_key", "rtmp") == "rtmp://live.twitch.tv/app/live_key"
    assert build_destination_url("srt://example.com:9000?streamid=pub", "ignored", "srt") == "srt://example.com:9000?streamid=pub"


def test_mediamtx_config_and_webhooks(app_client):
    client, _ = app_client
    cfg = render_mediamtx_config()
    text = cfg.read_text("utf-8")
    assert "rtmpAddress:" in text and "srtAddress:" in text and "authMethod: http" in text

    login_as(client, "admin", "Admin@123")
    slot = client.post("/api/live/slots", json={"name": "Cam 1", "slug": "cam1", "auto_on_connect": True}).json()
    key = slot["stream_key"]
    assert key and key != "••••••••"

    # Bad key rejected
    bad = client.post("/internal/mediamtx/auth", json={"action": "publish", "path": "live/cam1", "password": "wrong", "ip": "1.2.3.4"})
    assert bad.status_code == 401

    # Valid key allowed
    ok = client.post("/internal/mediamtx/auth", json={"action": "publish", "path": "live/cam1", "password": key, "ip": "1.2.3.4"})
    assert ok.status_code == 200

    # Ready hook marks online & triggers auto_on_connect cut request
    rdy = client.post("/internal/mediamtx/ready?path=live/cam1")
    assert rdy.status_code == 200
    from app.engine.state import state_hub
    cut = state_hub.pop_live_cut()
    assert cut is not None and cut["slot_id"] == slot["id"]
