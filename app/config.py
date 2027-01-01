from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Server & Ports
    host: str = "0.0.0.0"
    http_port: int = 10000
    rtmp_port: int = 1935
    srt_port: int = 8890
    mediamtx_api_port: int = 9997
    mediamtx_hls_port: int = 8888
    mediamtx_enabled: bool = True
    mediamtx_bin: str = "runtime/bin/mediamtx"

    # Security
    secret_key: str = "change-me-dev-secret-key-247stream-broadcast"
    default_admin_user: str = "admin"
    default_admin_pass: str = "Admin@123"
    session_cookie_name: str = "stream247_session"
    session_max_age: int = 60 * 60 * 24 * 7  # 7 days

    # Paths & Storage
    data_dir: str = "data"
    runtime_dir: str = "runtime"
    media_dir: str = "data/media"
    cg_cache_dir: str = "data/cg_cache"
    fonts_dir: str = "data/fonts"
    db_path: str = "data/playout.db"
    disk_quota_gb: float = 32.0

    # Broadcast Master Profile (Altare 1080p25 default)
    timezone: str = "Asia/Ho_Chi_Minh"
    master_width: int = 1920
    master_height: int = 1080
    master_fps: int = 25
    master_video_bitrate: str = "4000k"
    master_audio_bitrate: str = "128k"
    x264_preset: str = "ultrafast"
    x264_threads: int = 2
    master_mode: str = "compositor"  # compositor | passthrough

    # Graphics (CG)
    cg_backend: str = "native"  # native | html_ondemand | html_live

    # Google Drive
    google_service_account_json: str = ""

    # Watchdog & Binaries
    cpu_warn_percent: float = 90.0
    cpu_crit_percent: float = 115.0
    auto_start_playout: bool = True
    ffmpeg_bin: str = "ffmpeg"
    ffprobe_bin: str = "ffprobe"
    zmq_port: int = 5556
    switcher_ts_port: int = 19001

    # Internal token for MediaMTX loopback webhooks
    internal_webhook_token: str = ""

    def ensure_dirs(self) -> None:
        for p in (
            self.data_dir,
            self.runtime_dir,
            self.media_dir,
            self.cg_cache_dir,
            self.fonts_dir,
            os.path.join(self.runtime_dir, "hls"),
            os.path.join(self.runtime_dir, "cg"),
            os.path.join(self.runtime_dir, "bin"),
            os.path.join(self.data_dir, "backups"),
            os.path.join(self.data_dir, "normalized"),
        ):
            Path(p).mkdir(parents=True, exist_ok=True)

    @property
    def hls_dir(self) -> Path:
        return Path(self.runtime_dir) / "hls"

    @property
    def cg_runtime_dir(self) -> Path:
        return Path(self.runtime_dir) / "cg"

    @property
    def backups_dir(self) -> Path:
        return Path(self.data_dir) / "backups"

    @property
    def normalized_dir(self) -> Path:
        return Path(self.data_dir) / "normalized"

    @property
    def master_rtmp_url(self) -> str:
        return f"rtmp://127.0.0.1:{self.rtmp_port}/internal/master"

    @property
    def switcher_udp_url(self) -> str:
        return f"udp://127.0.0.1:{self.switcher_ts_port}?pkt_size=1316"

    @property
    def zmq_url(self) -> str:
        return f"tcp://127.0.0.1:{self.zmq_port}"


    def _resolve_port(self) -> int:
        for env_name in ("HTTP_PORT", "SERVER_PORT", "PORT"):
            raw = os.environ.get(env_name, "").strip()
            if raw.isdigit():
                return int(raw)
        return self.http_port

    def _resolve_secret_key(self) -> str:
        env_key = os.environ.get("SECRET_KEY", "").strip()
        if env_key and not env_key.startswith("change-me"):
            return env_key
        key_file = Path(self.data_dir) / ".secret_key"
        try:
            key_file.parent.mkdir(parents=True, exist_ok=True)
            if key_file.exists():
                saved = key_file.read_text(encoding="utf-8").strip()
                if len(saved) >= 32:
                    return saved
            import secrets
            generated = secrets.token_urlsafe(48)
            key_file.write_text(generated, encoding="utf-8")
            try:
                os.chmod(key_file, 0o600)
            except OSError:
                pass
            return generated
        except OSError:
            return self.secret_key

    def model_post_init(self, __context) -> None:
        self.http_port = self._resolve_port()
        self.secret_key = self._resolve_secret_key()


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.ensure_dirs()
    return s
