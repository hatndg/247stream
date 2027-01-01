from __future__ import annotations

import os
import platform
import secrets
import shutil
import subprocess
import tarfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from sqlalchemy import select

from app.auth.security import verify_password
from app.config import get_settings
from app.db.database import db_session
from app.db.models import LiveSlot
from app.engine.state import state_hub

router = APIRouter(prefix="/internal/mediamtx", tags=["mediamtx-internal"])

MEDIAMTX_VERSION = "v1.11.3"


def render_mediamtx_config() -> Path:
    settings = get_settings()
    cfg_path = Path(settings.runtime_dir) / "mediamtx.yml"
    webhook_base = f"http://127.0.0.1:{settings.http_port}/internal/mediamtx"
    # Escape & keep MediaMTX YAML clean for both local and Altare deployments
    content = f"""logLevel: warn
api: yes
apiAddress: 127.0.0.1:{settings.mediamtx_api_port}

rtmp: yes
rtmpAddress: :{settings.rtmp_port}

srt: yes
srtAddress: :{settings.srt_port}

hls: yes
hlsAddress: 127.0.0.1:{settings.mediamtx_hls_port}
hlsVariant: lowLatency
hlsSegmentDuration: 1s
hlsPartDuration: 250ms
hlsAlwaysRemux: yes

authMethod: http
authHTTPAddress: {webhook_base}/auth
authHTTPExclude:
  - action: read
    path: ~^internal/.*$
  - action: publish
    path: ~^internal/.*$
  - action: api

paths:
  "~^live/.+$":
    runOnReady: >
      python3 -c "import urllib.request, os; urllib.request.urlopen(urllib.request.Request('{webhook_base}/ready?path=' + os.environ.get('MTX_PATH',''), method='POST'))"
    runOnNotReady: >
      python3 -c "import urllib.request, os; urllib.request.urlopen(urllib.request.Request('{webhook_base}/notready?path=' + os.environ.get('MTX_PATH',''), method='POST'))"
  "internal/master":
    source: publisher
"""
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    cfg_path.write_text(content, encoding="utf-8")
    return cfg_path


def _detect_mediamtx_arch() -> str | None:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "linux_amd64"
    if machine in ("aarch64", "arm64"):
        return "linux_arm64v8"
    return None


def ensure_mediamtx_binary(auto_download: bool = True) -> Path | None:
    settings = get_settings()
    configured = Path(settings.mediamtx_bin)
    if configured.exists() and os.access(configured, os.X_OK):
        return configured
    in_path = shutil.which("mediamtx")
    if in_path:
        return Path(in_path)
    if not auto_download:
        return None

    arch = _detect_mediamtx_arch()
    if not arch:
        return None

    url = f"https://github.com/bluenviron/mediamtx/releases/download/{MEDIAMTX_VERSION}/mediamtx_{MEDIAMTX_VERSION}_{arch}.tar.gz"
    tar_path = configured.parent / "mediamtx.tar.gz"
    configured.parent.mkdir(parents=True, exist_ok=True)
    try:
        with httpx.Client(follow_redirects=True, timeout=60) as client:
            with client.stream("GET", url) as resp:
                resp.raise_for_status()
                with tar_path.open("wb") as f:
                    for chunk in resp.iter_bytes():
                        f.write(chunk)
        with tarfile.open(tar_path, "r:gz") as tf:
            for member in tf.getmembers():
                if member.name.endswith("mediamtx") and member.isfile():
                    extracted = tf.extractfile(member)
                    if extracted:
                        configured.write_bytes(extracted.read())
                        configured.chmod(0o755)
                        break
        tar_path.unlink(missing_ok=True)
        return configured if configured.exists() else None
    except Exception as exc:
        print(f"[MediaMTX] Could not auto-download binary: {exc}")
        tar_path.unlink(missing_ok=True)
        return None


class MediaMTXSupervisor:
    """Pure-Python supervisor for the local MediaMTX process."""

    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self, auto_download: bool = True) -> None:
        if not get_settings().mediamtx_enabled:
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, args=(auto_download,), daemon=True, name="mediamtx-supervisor"
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._proc and self._proc.poll() is None:
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        state_hub.update(mediamtx_running=False)

    def _wait_rtmp_port(self, port: int, timeout_sec: float = 8.0) -> bool:
        import socket
        deadline = time.time() + timeout_sec
        while time.time() < deadline and not self._stop_event.is_set():
            if self._proc and self._proc.poll() is not None:
                return False
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                    return True
            except OSError:
                time.sleep(0.25)
        return False

    def _run_loop(self, auto_download: bool) -> None:
        settings = get_settings()
        while not self._stop_event.is_set():
            binary = ensure_mediamtx_binary(auto_download=auto_download)
            if not binary:
                print("[MediaMTX] Binary unavailable — running without RTMP/SRT ingest server.")
                state_hub.update(mediamtx_running=False)
                self._stop_event.wait(30)
                continue
            cfg_path = render_mediamtx_config()
            try:
                self._proc = subprocess.Popen(
                    [str(binary), str(cfg_path)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.STDOUT,
                )
                ready = self._wait_rtmp_port(settings.rtmp_port)
                if ready:
                    state_hub.update(mediamtx_running=True)
                    print(f"[MediaMTX] Listening on RTMP :{settings.rtmp_port}, SRT :{settings.srt_port} — restarting compositor to publish internal/master")
                    try:
                        from app.engine.compositor import compositor
                        compositor.restart()
                    except Exception:
                        pass
                else:
                    print(f"[MediaMTX] Warning: RTMP port :{settings.rtmp_port} did not open in time.")
                while not self._stop_event.is_set():
                    if self._proc.poll() is not None:
                        break
                    time.sleep(1)
            except Exception as exc:
                print(f"[MediaMTX] Error: {exc}")
            finally:
                state_hub.update(mediamtx_running=False)
            if not self._stop_event.is_set():
                time.sleep(3)


def is_master_published() -> bool:
    """Check via MediaMTX REST API whether internal/master currently has an active publisher."""
    if not state_hub.snapshot.mediamtx_running:
        return False
    settings = get_settings()
    try:
        with httpx.Client(timeout=1.5) as client:
            r = client.get(f"http://127.0.0.1:{settings.mediamtx_api_port}/v3/paths/get/internal/master")
            if r.status_code == 200:
                return bool(r.json().get("ready", False))
    except Exception:
        pass
    return False


mediamtx_supervisor = MediaMTXSupervisor()


def _verify_loopback(request: Request) -> None:
    host = request.client.host if request.client else ""
    if host not in ("127.0.0.1", "::1", "localhost", "testclient"):
        raise HTTPException(status_code=403, detail="Internal webhook only")


@router.post("/auth")
async def mediamtx_auth(request: Request):
    """HTTP authentication callback invoked by MediaMTX on publish/read."""
    _verify_loopback(request)
    body = await request.json()
    action = body.get("action", "")
    path = str(body.get("path", "")).strip("/")
    password = str(body.get("password", "") or "")
    query = str(body.get("query", "") or "")
    ip = str(body.get("ip", "") or "")

    # Allow internal loopback publisher/readers unconditionally
    if path.startswith("internal/") and ip in ("127.0.0.1", "::1"):
        return PlainTextResponse("ok", status_code=200)

    # Extract stream key from query string (?key=...) or password field
    if not password and "key=" in query:
        for part in query.split("&"):
            if part.startswith("key="):
                password = part.split("=", 1)[1]
                break

    if action == "read" and path.startswith("live/") and ip in ("127.0.0.1", "::1"):
        return PlainTextResponse("ok", status_code=200)

    if action == "publish" and path.startswith("live/"):
        with db_session() as db:
            slot = db.execute(select(LiveSlot).where(LiveSlot.ingest_path == path)).scalar_one_or_none()
            if not slot or not slot.is_enabled:
                raise HTTPException(status_code=401, detail="Slot disabled or not found")
            if verify_password(password, slot.stream_key_hash):
                return PlainTextResponse("ok", status_code=200)
        raise HTTPException(status_code=401, detail="Invalid stream key")

    raise HTTPException(status_code=401, detail="Unauthorized")


def _refresh_online_list() -> list[int]:
    with db_session() as db:
        ids = list(db.execute(select(LiveSlot.id).where(LiveSlot.is_online.is_(True))).scalars().all())
    state_hub.update(live_slots_online=ids)
    return ids


@router.post("/ready")
def mediamtx_ready(request: Request, path: str = Query(...)):
    _verify_loopback(request)
    clean_path = path.strip("/")
    auto_cut_slot_id = None
    with db_session() as db:
        slot = db.execute(select(LiveSlot).where(LiveSlot.ingest_path == clean_path)).scalar_one_or_none()
        if slot:
            slot.is_online = True
            slot.last_online_at = datetime.now(timezone.utc)
            if slot.auto_on_connect and slot.is_enabled:
                auto_cut_slot_id = slot.id
    _refresh_online_list()
    if auto_cut_slot_id is not None:
        state_hub.request_live_cut(auto_cut_slot_id, reason="auto_on_connect")
    return {"ok": True}


@router.post("/notready")
def mediamtx_notready(request: Request, path: str = Query(...)):
    _verify_loopback(request)
    clean_path = path.strip("/")
    with db_session() as db:
        slot = db.execute(select(LiveSlot).where(LiveSlot.ingest_path == clean_path)).scalar_one_or_none()
        if slot:
            slot.is_online = False
    _refresh_online_list()
    return {"ok": True}
