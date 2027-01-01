from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True, nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(20), nullable=False, default="viewer")
    # roles: admin | operator | editor | viewer
    must_change_password: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    last_login_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class MediaAsset(Base):
    __tablename__ = "media_assets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    source_type: Mapped[str] = mapped_column(String(20), nullable=False, default="local")
    # local | gdrive | url | slate
    source_ref: Mapped[str] = mapped_column(Text, nullable=False, default="")
    local_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    normalized_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    category: Mapped[str] = mapped_column(String(20), nullable=False, default="program")
    # program | ad | filler | slate | bumper
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    fps: Mapped[float] = mapped_column(Float, default=0.0)
    codec_v: Mapped[str] = mapped_column(String(40), default="")
    codec_a: Mapped[str] = mapped_column(String(40), default="")
    in_ms: Mapped[int] = mapped_column(Integer, default=0)
    out_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    file_size: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(20), default="ready")
    # ready | downloading | normalizing | error | missing
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    @property
    def effective_duration_ms(self) -> int:
        end = self.out_ms if self.out_ms and self.out_ms > self.in_ms else self.duration_ms
        return max(0, end - self.in_ms)

    @property
    def playback_path(self) -> Optional[str]:
        return self.normalized_path or self.local_path or (self.source_ref if self.source_type == "url" else None)


class LiveSlot(Base):
    __tablename__ = "live_slots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    ingest_path: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    # e.g. live/cam1
    stream_key_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    stream_key_enc: Mapped[str] = mapped_column(Text, nullable=False, default="")
    srt_passphrase_enc: Mapped[str] = mapped_column(Text, nullable=False, default="")
    auto_on_connect: Mapped[bool] = mapped_column(Boolean, default=False)
    grace_timeout_sec: Mapped[int] = mapped_column(Integer, default=3)
    priority: Mapped[int] = mapped_column(Integer, default=10)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    is_online: Mapped[bool] = mapped_column(Boolean, default=False)
    last_online_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AdBlock(Base):
    __tablename__ = "ad_blocks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    target_duration_ms: Mapped[int] = mapped_column(Integer, default=120000)
    scte35_splice_id: Mapped[int] = mapped_column(Integer, default=1)
    pre_roll_sec: Mapped[int] = mapped_column(Integer, default=0)
    auto_fill_filler: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    items: Mapped[list[AdBlockItem]] = relationship(
        "AdBlockItem", back_populates="ad_block", cascade="all, delete-orphan", order_by="AdBlockItem.position"
    )


class AdBlockItem(Base):
    __tablename__ = "ad_block_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ad_block_id: Mapped[int] = mapped_column(ForeignKey("ad_blocks.id", ondelete="CASCADE"), nullable=False)
    asset_id: Mapped[int] = mapped_column(ForeignKey("media_assets.id", ondelete="CASCADE"), nullable=False)
    position: Mapped[int] = mapped_column(Integer, default=0)

    ad_block: Mapped[AdBlock] = relationship("AdBlock", back_populates="items")
    asset: Mapped[MediaAsset] = relationship("MediaAsset")


class CgTemplate(Base):
    __tablename__ = "cg_templates"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    cg_type: Mapped[str] = mapped_column(String(30), nullable=False)
    # logo | lower_third | ticker | clock | breaking_news | html_custom
    backend: Mapped[str] = mapped_column(String(20), nullable=False, default="native")
    # native | html_ondemand | html_live
    layer_index: Mapped[int] = mapped_column(Integer, default=1)
    position_x: Mapped[int] = mapped_column(Integer, default=48)
    position_y: Mapped[int] = mapped_column(Integer, default=36)
    width: Mapped[int] = mapped_column(Integer, default=0)
    height: Mapped[int] = mapped_column(Integer, default=0)
    config_json: Mapped[str] = mapped_column(Text, default="{}")
    html_source: Mapped[str] = mapped_column(Text, default="")
    cached_asset_path: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    animation_spec: Mapped[str] = mapped_column(Text, default="{}")
    is_visible: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class CgEvent(Base):
    __tablename__ = "cg_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    template_id: Mapped[int] = mapped_column(ForeignKey("cg_templates.id", ondelete="CASCADE"), nullable=False)
    is_visible: Mapped[bool] = mapped_column(Boolean, default=False)
    override_text_json: Mapped[str] = mapped_column(Text, default="{}")
    auto_hide_sec: Mapped[int] = mapped_column(Integer, default=0)
    scheduled_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    scheduled_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    triggered_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    template: Mapped[CgTemplate] = relationship("CgTemplate")


class RelaySource(Base):
    __tablename__ = "relay_sources"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    source_url: Mapped[str] = mapped_column(Text, nullable=False)
    protocol: Mapped[str] = mapped_column(String(16), default="hls")
    # hls | rtsp | rtmp | rtmps | srt | http
    user_agent: Mapped[str] = mapped_column(Text, default="")
    referer: Mapped[str] = mapped_column(Text, default="")
    use_live_logo: Mapped[bool] = mapped_column(Boolean, default=True)
    auto_reconnect: Mapped[bool] = mapped_column(Boolean, default=True)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class RundownItem(Base):
    __tablename__ = "rundown_items"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    position: Mapped[int] = mapped_column(Integer, default=0, index=True)
    title: Mapped[str] = mapped_column(String(255), default="")
    item_type: Mapped[str] = mapped_column(String(20), nullable=False, default="media")
    # media | ad_block | live_slot | graphic_cue | relay
    asset_id: Mapped[Optional[int]] = mapped_column(ForeignKey("media_assets.id", ondelete="SET NULL"), nullable=True)
    ad_block_id: Mapped[Optional[int]] = mapped_column(ForeignKey("ad_blocks.id", ondelete="SET NULL"), nullable=True)
    live_slot_id: Mapped[Optional[int]] = mapped_column(ForeignKey("live_slots.id", ondelete="SET NULL"), nullable=True)
    cg_template_id: Mapped[Optional[int]] = mapped_column(ForeignKey("cg_templates.id", ondelete="SET NULL"), nullable=True)
    relay_source_id: Mapped[Optional[int]] = mapped_column(ForeignKey("relay_sources.id", ondelete="SET NULL"), nullable=True)
    start_mode: Mapped[str] = mapped_column(String(20), default="sequential")
    # sequential | hard | soft
    scheduled_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    planned_duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    loop_count: Mapped[int] = mapped_column(Integer, default=1)
    payload_json: Mapped[str] = mapped_column(Text, default="{}")
    status: Mapped[str] = mapped_column(String(20), default="queued")
    # queued | cued | playing | played | skipped | error
    played_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)

    asset: Mapped[Optional[MediaAsset]] = relationship("MediaAsset")
    ad_block: Mapped[Optional[AdBlock]] = relationship("AdBlock")
    live_slot: Mapped[Optional[LiveSlot]] = relationship("LiveSlot")
    cg_template: Mapped[Optional[CgTemplate]] = relationship("CgTemplate")
    relay_source: Mapped[Optional[RelaySource]] = relationship("RelaySource")


class Destination(Base):
    __tablename__ = "destinations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    platform: Mapped[str] = mapped_column(String(30), default="rtmp")
    # youtube | facebook | twitch | rtmp | srt
    protocol: Mapped[str] = mapped_column(String(10), default="rtmp")
    # rtmp | rtmps | srt
    url: Mapped[str] = mapped_column(Text, nullable=False)
    stream_key_enc: Mapped[str] = mapped_column(Text, default="")
    scte35_enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    status: Mapped[str] = mapped_column(String(20), default="stopped")
    # stopped | connecting | live | reconnecting | error
    reconnect_count: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    bitrate_kbps: Mapped[float] = mapped_column(Float, default=0.0)
    fps: Mapped[float] = mapped_column(Float, default=0.0)
    uptime_sec: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    value_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AsRunLog(Base):
    __tablename__ = "as_run_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    rundown_item_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    event_type: Mapped[str] = mapped_column(String(30), nullable=False)
    # program | ad_break | live_override | slate_fallback | graphic
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    source_ref: Mapped[str] = mapped_column(Text, default="")
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    ended_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_ms: Mapped[int] = mapped_column(Integer, default=0)
    scte35_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reason: Mapped[str] = mapped_column(String(120), default="")


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    user_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    username: Mapped[str] = mapped_column(String(64), default="system")
    action: Mapped[str] = mapped_column(String(80), nullable=False)
    detail: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
