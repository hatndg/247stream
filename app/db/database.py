from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Generator

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import Session, sessionmaker

from app.config import get_settings
from app.db.models import Base, CgTemplate, Setting, User

_engine = None
_SessionLocal = None


def _configure_sqlite(dbapi_conn, _connection_record):
    cursor = dbapi_conn.cursor()
    cursor.execute("PRAGMA journal_mode=WAL;")
    cursor.execute("PRAGMA synchronous=NORMAL;")
    cursor.execute("PRAGMA busy_timeout=5000;")
    cursor.execute("PRAGMA foreign_keys=ON;")
    cursor.close()


def init_engine(db_path: str | None = None):
    global _engine, _SessionLocal
    settings = get_settings()
    path = db_path or settings.db_path
    url = f"sqlite:///{path}" if path != ":memory:" else "sqlite:///:memory:"
    connect_args = {"check_same_thread": False}
    _engine = create_engine(url, connect_args=connect_args, future=True)
    event.listen(_engine, "connect", _configure_sqlite)
    _SessionLocal = sessionmaker(bind=_engine, autoflush=False, autocommit=False, expire_on_commit=False)
    Base.metadata.create_all(bind=_engine)
    # Safe lightweight column migration for existing SQLite databases
    with _engine.begin() as conn:
        cols = {row[1] for row in conn.exec_driver_sql("PRAGMA table_info(rundown_items)").fetchall()}
        if "relay_source_id" not in cols:
            conn.exec_driver_sql("ALTER TABLE rundown_items ADD COLUMN relay_source_id INTEGER")
    return _engine


def get_engine():
    if _engine is None:
        return init_engine()
    return _engine


def get_session_factory():
    if _SessionLocal is None:
        init_engine()
    return _SessionLocal


@contextmanager
def db_session() -> Generator[Session, None, None]:
    factory = get_session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_db() -> Generator[Session, None, None]:
    factory = get_session_factory()
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_setting(session: Session, key: str, default=None):
    row = session.get(Setting, key)
    if not row:
        return default
    try:
        return json.loads(row.value_json)
    except json.JSONDecodeError:
        return default


def set_setting(session: Session, key: str, value) -> None:
    row = session.get(Setting, key)
    payload = json.dumps(value, ensure_ascii=False)
    if row:
        row.value_json = payload
    else:
        session.add(Setting(key=key, value_json=payload))


def seed_defaults(session: Session) -> None:
    from app.auth.security import hash_password

    settings = get_settings()

    # Seed default admin if no users exist
    existing_user = session.execute(select(User).limit(1)).scalar_one_or_none()
    if not existing_user:
        session.add(
            User(
                username=settings.default_admin_user,
                password_hash=hash_password(settings.default_admin_pass),
                role="admin",
                must_change_password=True,
                is_active=True,
            )
        )

    defaults = {
        "channel_name": "247TV Live",
        "timezone": settings.timezone,
        "master_width": settings.master_width,
        "master_height": settings.master_height,
        "master_fps": settings.master_fps,
        "master_video_bitrate": settings.master_video_bitrate,
        "master_audio_bitrate": settings.master_audio_bitrate,
        "x264_preset": settings.x264_preset,
        "x264_threads": settings.x264_threads,
        "master_mode": settings.master_mode,
        "cg_backend": settings.cg_backend,
        "disk_quota_gb": settings.disk_quota_gb,
        "loop_rundown": True,
        "fallback_asset_id": None,
        "fallback_mode": "testcard",  # testcard | slate
        "testcard_tone": False,
        "testcard_title": "",
        "testcard_subtitle": "",
        "testcard_badge": "TEST CARD  •  {w}x{h}p{fps}  •  NO PROGRAM",
        "slate_title": "247TV — SẼ PHÁT SÓNG TRONG GIÂY LÁT",
        "slate_subtitle": "Hệ thống phát sóng tự động 24/7",
    }
    for k, v in defaults.items():
        if session.get(Setting, k) is None:
            set_setting(session, k, v)

    # Seed starter CG templates so MCR works immediately
    if not session.execute(select(CgTemplate).limit(1)).scalar_one_or_none():
        session.add_all(
            [
                CgTemplate(
                    name="Logo kênh (Thường)",
                    cg_type="logo",
                    backend="native",
                    layer_index=6,
                    position_x=40,
                    position_y=32,
                    width=160,
                    height=0,
                    config_json=json.dumps(
                        {
                            "anchor": "top_right",
                            "opacity": 0.9,
                            "auto_switch": True,
                        },
                        ensure_ascii=False,
                    ),
                    is_visible=True,
                ),
                CgTemplate(
                    name="Logo kênh (LIVE)",
                    cg_type="logo_live",
                    backend="native",
                    layer_index=6,
                    position_x=40,
                    position_y=32,
                    width=160,
                    height=0,
                    config_json=json.dumps(
                        {
                            "anchor": "top_right",
                            "opacity": 0.95,
                            "auto_switch": True,
                        },
                        ensure_ascii=False,
                    ),
                    is_visible=True,
                ),
                CgTemplate(
                    name="Đồng hồ phát sóng",
                    cg_type="clock",
                    backend="native",
                    layer_index=7,
                    position_x=24,
                    position_y=20,
                    config_json=json.dumps(
                        {
                            "format": "%H:%M:%S",
                            "font_name": "Myriad Pro",
                            "font_size": 24,
                            "color": "#FFFFFF",
                            "shadow_opacity": 0.75,
                            "anchor": "bottom_left",
                            "show_date": False,
                        },
                        ensure_ascii=False,
                    ),
                    is_visible=True,
                ),
                CgTemplate(
                    name="Chữ chạy (Ticker)",
                    cg_type="ticker",
                    backend="native",
                    layer_index=2,
                    position_x=0,
                    position_y=1016,
                    width=1920,
                    height=64,
                    config_json=json.dumps(
                        {
                            "text": "Chào mừng đến với 247TV • Hệ thống phát sóng truyền hình tự động 24/7 • Cập nhật tin tức nóng hổi liên tục",
                            "speed": 140,
                            "font_size": 30,
                            "color": "#FFFFFF",
                            "bg_color": "#0F172A",
                            "accent_color": "#E11D48",
                            "label": "TIN MỚI",
                        },
                        ensure_ascii=False,
                    ),
                    is_visible=False,
                ),
                CgTemplate(
                    name="Lower-Third (Tên nhân vật)",
                    cg_type="lower_third",
                    backend="native",
                    layer_index=4,
                    position_x=80,
                    position_y=840,
                    width=820,
                    height=130,
                    config_json=json.dumps(
                        {
                            "title": "NGUYỄN VĂN A",
                            "subtitle": "Phóng viên trực tiếp tại hiện trường",
                            "accent_color": "#2563EB",
                            "bg_color": "#0F172A",
                            "color": "#FFFFFF",
                            "font_size": 36,
                        },
                        ensure_ascii=False,
                    ),
                    is_visible=False,
                ),
                CgTemplate(
                    name="Thanh Breaking News",
                    cg_type="breaking_news",
                    backend="native",
                    layer_index=5,
                    position_x=80,
                    position_y=760,
                    width=1200,
                    height=72,
                    config_json=json.dumps(
                        {
                            "label": "TIN KHẨN",
                            "text": "Thông tin trực tiếp đang được cập nhật...",
                            "accent_color": "#DC2626",
                            "color": "#FFFFFF",
                            "font_size": 32,
                        },
                        ensure_ascii=False,
                    ),
                    is_visible=False,
                ),
            ]
        )
    else:
        # Upgrade existing DBs cleanly: ensure dual logo slots exist & migrate old red LIVE clock
        if not session.execute(select(CgTemplate).where(CgTemplate.cg_type == "logo")).scalar_one_or_none():
            session.add(
                CgTemplate(
                    name="Logo kênh (Thường)",
                    cg_type="logo",
                    backend="native",
                    layer_index=6,
                    position_x=40,
                    position_y=32,
                    width=160,
                    height=0,
                    config_json=json.dumps({"anchor": "top_right", "opacity": 0.9, "auto_switch": True}, ensure_ascii=False),
                    is_visible=True,
                )
            )
        if not session.execute(select(CgTemplate).where(CgTemplate.cg_type == "logo_live")).scalar_one_or_none():
            session.add(
                CgTemplate(
                    name="Logo kênh (LIVE)",
                    cg_type="logo_live",
                    backend="native",
                    layer_index=6,
                    position_x=40,
                    position_y=32,
                    width=160,
                    height=0,
                    config_json=json.dumps({"anchor": "top_right", "opacity": 0.95, "auto_switch": True}, ensure_ascii=False),
                    is_visible=True,
                )
            )
        clk = session.execute(select(CgTemplate).where(CgTemplate.cg_type == "clock")).scalars().first()
        if clk:
            try:
                ccfg = json.loads(clk.config_json or "{}")
            except json.JSONDecodeError:
                ccfg = {}
            if ccfg.get("label") == "LIVE" and ccfg.get("bg_color") == "#C62828":
                clk.position_x = 24
                clk.position_y = 20
                clk.config_json = json.dumps(
                    {
                        "format": "%H:%M:%S",
                        "font_name": "Myriad Pro",
                        "font_size": 24,
                        "color": "#FFFFFF",
                        "shadow_opacity": 0.75,
                        "anchor": "bottom_left",
                        "show_date": False,
                    },
                    ensure_ascii=False,
                )

