from __future__ import annotations

from datetime import datetime, timedelta, timezone

from app.db.database import db_session
from app.db.models import AdBlock, AdBlockItem, MediaAsset, RundownItem
from app.scheduler.engine import resolve_ad_block_plan, select_next_rundown_item
from tests.conftest import login_as


def test_rundown_hard_start_priority_and_reorder(app_client):
    client, _ = app_client
    login_as(client, "admin", "Admin@123")

    a = client.post("/api/rundown", json={"title": "Seq A", "item_type": "media"}).json()
    b = client.post("/api/rundown", json={"title": "Seq B", "item_type": "media"}).json()
    due_time = (datetime.now(timezone.utc) - timedelta(seconds=10)).isoformat()
    c = client.post(
        "/api/rundown",
        json={"title": "Hard News", "item_type": "media", "start_mode": "hard", "scheduled_at": due_time},
    ).json()

    with db_session() as db:
        picked = select_next_rundown_item(db)
        assert picked is not None and picked.id == c["id"]

    # Reorder and verify
    r = client.post("/api/rundown/reorder", json={"ordered_ids": [b["id"], a["id"], c["id"]]})
    assert r.status_code == 200
    items = client.get("/api/rundown").json()["items"]
    assert [i["id"] for i in items] == [b["id"], a["id"], c["id"]]


def test_ad_block_autofill_filler(app_client):
    _client, settings = app_client
    with db_session() as db:
        fake_ad = settings.media_dir
        from pathlib import Path
        ad_file = Path(fake_ad) / "ad1.mp4"
        ad_file.write_bytes(b"fake")
        asset = MediaAsset(
            title="Ad 1", source_type="local", local_path=str(ad_file), category="ad", duration_ms=15000, status="ready"
        )
        db.add(asset)
        db.flush()
        block = AdBlock(name="Break 1", target_duration_ms=45000, scte35_splice_id=7, auto_fill_filler=True)
        db.add(block)
        db.flush()
        db.add(AdBlockItem(ad_block_id=block.id, asset_id=asset.id, position=0))
        db.flush()

        plan, total_ms = resolve_ad_block_plan(db, block)
        assert len(plan) == 2  # Ad 1 (15s) + Filler Slate (30s)
        assert total_ms == 45000
        assert plan[1][1].kind == "slate"
        assert plan[1][1].max_duration_sec == 30.0
