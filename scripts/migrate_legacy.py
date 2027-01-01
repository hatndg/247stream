#!/usr/bin/env python3
"""One-time migration helper from legacy streams.json to SQLite playout.db."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.auth.security import encrypt_secret
from app.db.database import db_session, init_engine, seed_defaults
from app.db.models import Destination, MediaAsset, RundownItem


def migrate(legacy_file: Path) -> None:
    init_engine()
    if not legacy_file.exists():
        print(f"No legacy file found at {legacy_file}")
        return

    with legacy_file.open("r", encoding="utf-8") as f:
        streams = json.load(f)

    if not isinstance(streams, list):
        print("Legacy streams.json format unexpected.")
        return

    with db_session() as db:
        seed_defaults(db)
        for idx, s in enumerate(streams):
            src = str(s.get("src", "")).strip()
            name = str(s.get("name", f"Legacy Stream {idx + 1}"))
            if src:
                is_url = src.startswith(("http://", "https://", "rtmp://", "rtsp://"))
                asset = MediaAsset(
                    title=name,
                    source_type="url" if is_url else "local",
                    source_ref=src,
                    local_path=None if is_url else src,
                    category="program",
                    status="ready",
                )
                db.add(asset)
                db.flush()
                db.add(
                    RundownItem(
                        position=idx,
                        title=name,
                        item_type="media",
                        asset_id=asset.id,
                        start_mode="sequential",
                        loop_count=0 if s.get("loop") else 1,
                    )
                )

            for d_idx, dest in enumerate(s.get("dests", [])):
                dest = str(dest).strip()
                if not dest:
                    continue
                protocol = "srt" if dest.startswith("srt://") else ("rtmps" if dest.startswith("rtmps://") else "rtmp")
                db.add(
                    Destination(
                        name=f"{name} - Dest {d_idx + 1}",
                        platform=protocol,
                        protocol=protocol,
                        url=dest,
                        stream_key_enc=encrypt_secret(""),
                        enabled=False,
                    )
                )

    print(f"Migrated {len(streams)} legacy stream entries into SQLite.")


if __name__ == "__main__":
    target = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "streams.json"
    migrate(target)
