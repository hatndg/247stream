from __future__ import annotations

from datetime import datetime, timezone

from app.cg.base import ActiveCgLayer
from app.cg.native import generate_ass_document
from tests.conftest import login_as


def test_generate_ass_vietnamese_all_layers():
    layers = [
        ActiveCgLayer(id=1, name="Clock", cg_type="clock", backend="native", layer_index=3, position_x=48, position_y=36, width=0, height=0, config={"label": "LIVE", "format": "%H:%M:%S"}, is_visible=True),
        ActiveCgLayer(id=2, name="Ticker", cg_type="ticker", backend="native", layer_index=2, position_x=0, position_y=1016, width=1920, height=64, config={"label": "TIN MỚI", "text": "Bản tin thời sự tiếng Việt có dấu ă â đ ê ô ơ ư"}, is_visible=True),
        ActiveCgLayer(id=3, name="Lower Third", cg_type="lower_third", backend="native", layer_index=4, position_x=80, position_y=840, width=820, height=130, config={"title": "NGUYỄN VĂN A", "subtitle": "Phóng viên trực tiếp"}, is_visible=True),
        ActiveCgLayer(id=4, name="Hidden", cg_type="breaking_news", backend="native", layer_index=5, position_x=80, position_y=760, width=1200, height=72, config={"text": "Ẩn"}, is_visible=False),
    ]
    doc = generate_ass_document(layers, 1920, 1080, "Asia/Ho_Chi_Minh", datetime(2027, 1, 1, 5, 0, 0, tzinfo=timezone.utc))
    assert "PlayResX: 1920" in doc
    assert "PlayResY: 1080" in doc
    assert "12:00:00" in doc  # UTC+7
    assert "Bản tin thời sự tiếng Việt có dấu" in doc
    assert "NGUYỄN VĂN A" in doc
    assert "\\move(" in doc  # scrolling ticker animation
    assert "Ẩn" not in doc


def test_cg_api_toggle_and_update(app_client):
    client, settings = app_client
    login_as(client, "admin", "Admin@123")
    res = client.get("/api/cg/templates").json()
    assert len(res["templates"]) >= 4
    lt = next(t for t in res["templates"] if t["cg_type"] == "lower_third")
    updated = client.patch(f"/api/cg/templates/{lt['id']}", json={"is_visible": True, "config": {"title": "MC MINH ANH", "subtitle": "Bản tin 19h"}}).json()
    assert updated["is_visible"] is True
    ass_file = settings.cg_runtime_dir / "active_cg.ass"
    assert ass_file.exists()
    assert "MC MINH ANH" in ass_file.read_text("utf-8")


def test_live_clock_and_dual_logo_switching(app_client, tmp_path):
    from app.db.database import db_session
    from app.db.models import CgTemplate
    from app.engine.compositor import compositor
    from app.engine.state import state_hub

    _client, _settings = app_client
    normal_png = tmp_path / "logo_normal.png"
    live_png = tmp_path / "logo_live.png"
    normal_png.write_bytes(b"png1")
    live_png.write_bytes(b"png2")

    with db_session() as db:
        logo = db.query(CgTemplate).filter(CgTemplate.cg_type == "logo").first()
        logo_live = db.query(CgTemplate).filter(CgTemplate.cg_type == "logo_live").first()
        assert logo is not None and logo_live is not None
        logo.cached_asset_path = str(normal_png)
        logo.width = 180
        logo.height = 0
        logo.config_json = '{"anchor": "top_right", "opacity": 0.8, "auto_switch": true}'
        logo_live.cached_asset_path = str(live_png)
        logo_live.width = 200
        logo_live.height = 60
        logo_live.config_json = '{"anchor": "top_left", "opacity": 0.95, "auto_switch": true}'

    # Normal PLAYLIST mode uses regular logo + bottom-left live ticking drawtext clock
    state_hub.update(on_air_state="PLAYLIST")
    cmd_norm = compositor.build_command()
    fc_norm = cmd_norm[cmd_norm.index("-filter_complex") + 1]
    assert str(normal_png) in cmd_norm
    assert str(live_png) not in cmd_norm
    assert "scale=180:-1" in fc_norm
    assert "colorchannelmixer=aa=0.80" in fc_norm
    assert "overlay=x=W-w-40:y=32" in fc_norm
    assert "%{localtime\\:%X}" in fc_norm
    assert "x=24:y=h-th-20" in fc_norm
    assert "shadowcolor=black@0.75" in fc_norm
    assert "LIVE" not in fc_norm

    # LIVE_OVERRIDE mode automatically swaps to logo_live
    state_hub.update(on_air_state="LIVE_OVERRIDE")
    cmd_live = compositor.build_command()
    fc_live = cmd_live[cmd_live.index("-filter_complex") + 1]
    assert str(live_png) in cmd_live
    assert str(normal_png) not in cmd_live
    assert "scale=200:60" in fc_live
    assert "overlay=x=40:y=32" in fc_live

    # Restore clean state
    state_hub.update(on_air_state="SLATE_FILLER")

