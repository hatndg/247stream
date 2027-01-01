from __future__ import annotations

from app.db.auto_backup import auto_backup_manager, recover_stuck_playback_on_boot
from app.db.database import db_session, set_setting
from app.db.models import Destination, MediaAsset, RundownItem
from tests.conftest import login_as


def test_auto_backup_save_wipe_restore_and_resume_playing(app_client):
    client, settings = app_client
    login_as(client, "admin", "Admin@123")

    with db_session() as db:
        set_setting(db, "channel_name", "Kênh Test Recovery")
        set_setting(db, "fallback_mode", "testcard")
        dest = Destination(
            name="dplay+1",
            platform="rtmp",
            protocol="rtmp",
            url="rtmp://example.com/live/key123",
            enabled=True,
        )
        asset = MediaAsset(
            title="Show 1",
            source_type="local",
            local_path="/tmp/show1.mp4",
            category="program",
            status="ready",
        )
        db.add_all([dest, asset])
        db.flush()
        rd = RundownItem(
            position=0,
            title="Show 1",
            item_type="media",
            asset_id=asset.id,
            status="playing",  # simulate hard crash mid-broadcast
        )
        db.add(rd)

    # Save encrypted auto snapshot
    assert auto_backup_manager.save_now(force=True) is True
    assert (settings.backups_dir / "auto_snapshot.json").exists()

    # Simulate DB wipe on crash
    with db_session() as db:
        db.query(RundownItem).delete()
        db.query(Destination).delete()
        db.query(MediaAsset).delete()
        set_setting(db, "channel_name", "WIPED")

    # Auto-restore must recover everything with settings intact and reset 'playing' -> 'queued'
    counts = auto_backup_manager.try_restore_if_empty()
    assert counts is not None
    assert counts["destinations"] == 1
    assert counts["media_assets"] == 1
    assert counts["rundown_items"] == 1

    recover_stuck_playback_on_boot()

    with db_session() as db:
        from app.db.database import get_setting
        assert get_setting(db, "channel_name") == "Kênh Test Recovery"
        restored_dest = db.query(Destination).first()
        assert restored_dest is not None and restored_dest.enabled is True
        restored_rd = db.query(RundownItem).first()
        assert restored_rd is not None and restored_rd.status == "queued"
