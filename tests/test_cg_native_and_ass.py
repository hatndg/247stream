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
