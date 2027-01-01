from __future__ import annotations

import io
import json

from tests.conftest import login_as


def test_login_and_rbac_enforcement(app_client):
    client, _ = app_client

    # Unauthenticated blocked
    assert client.get("/api/system/state").status_code == 401
    assert client.get("/healthz").status_code == 200

    # Wrong password rejected
    r = client.post("/api/auth/login", json={"username": "admin", "password": "wrong"})
    assert r.status_code == 401

    # Admin login succeeds
    login_as(client, "admin", "Admin@123")
    me = client.get("/api/auth/me").json()
    assert me["username"] == "admin" and me["role"] == "admin"

    # Create viewer and editor accounts
    assert client.post("/api/users", json={"username": "viewer1", "password": "Password1", "role": "viewer"}).status_code == 200
    assert client.post("/api/users", json={"username": "editor1", "password": "Password1", "role": "editor"}).status_code == 200
    assert client.post("/api/auth/logout").status_code == 200

    # Viewer can read state, cannot create destination or manage users
    login_as(client, "viewer1", "Password1")
    assert client.get("/api/system/state").status_code == 200
    assert client.get("/api/users").status_code == 403
    assert client.post("/api/destinations", json={"name": "YT", "platform": "youtube"}).status_code == 403

    # Editor can create rundown item, cannot cut live (operator) or manage users (admin)
    login_as(client, "editor1", "Password1")
    assert client.post("/api/rundown", json={"title": "News", "item_type": "media"}).status_code == 200
    assert client.post("/api/live/return").status_code == 403
    assert client.get("/api/users").status_code == 403


def test_encrypted_backup_export_restore(app_client):
    client, _ = app_client
    login_as(client, "admin", "Admin@123")

    client.post("/api/destinations", json={"name": "YT Main", "platform": "youtube", "stream_key": "abcd-1234"})
    exp = client.post("/api/backup/export", data={"password": "backup-pass"})
    assert exp.status_code == 200
    bundle = exp.json()
    assert "salt" in bundle and "data" in bundle

    # Wrong password rejected
    bad = client.post(
        "/api/backup/restore",
        data={"password": "wrong-pass"},
        files={"backup_file": ("b.json", io.BytesIO(json.dumps(bundle).encode()), "application/json")},
    )
    assert bad.status_code == 400

    # Correct password succeeds
    ok = client.post(
        "/api/backup/restore",
        data={"password": "backup-pass"},
        files={"backup_file": ("b.json", io.BytesIO(json.dumps(bundle).encode()), "application/json")},
    )
    assert ok.status_code == 200
    dests = client.get("/api/destinations").json()
    assert len(dests) == 1 and dests[0]["name"] == "YT Main"
