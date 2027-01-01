from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


@pytest.fixture()
def app_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("AUTO_START_PLAYOUT", "false")
    monkeypatch.setenv("MEDIAMTX_ENABLED", "false")
    monkeypatch.setenv("DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("RUNTIME_DIR", str(tmp_path / "runtime"))
    monkeypatch.setenv("MEDIA_DIR", str(tmp_path / "data" / "media"))
    monkeypatch.setenv("CG_CACHE_DIR", str(tmp_path / "data" / "cg_cache"))
    monkeypatch.setenv("FONTS_DIR", str(tmp_path / "data" / "fonts"))
    monkeypatch.setenv("DB_PATH", str(tmp_path / "data" / "test.db"))
    monkeypatch.setenv("SECRET_KEY", "unit-test-secret-key-247stream")
    monkeypatch.setenv("DEFAULT_ADMIN_USER", "admin")
    monkeypatch.setenv("DEFAULT_ADMIN_PASS", "Admin@123")

    from app.config import get_settings
    from app.db.database import db_session, init_engine, seed_defaults

    get_settings.cache_clear()
    settings = get_settings()
    settings.ensure_dirs()
    init_engine(settings.db_path)
    with db_session() as db:
        seed_defaults(db)

    from app.main import app

    with TestClient(app) as client:
        yield client, settings

    get_settings.cache_clear()


def login_as(client: TestClient, username: str, password: str) -> None:
    res = client.post("/api/auth/login", json={"username": username, "password": password})
    assert res.status_code == 200, res.text
