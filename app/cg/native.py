from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from sqlalchemy import select

from app.cg.base import ActiveCgLayer
from app.config import get_settings
from app.db.database import db_session, get_setting
from app.db.models import CgTemplate
from app.engine.state import state_hub


def _hex_to_ass_color(hex_color: str, alpha: int = 0) -> str:
    """Convert #RRGGBB to ASS &HAABBGGRR format (alpha: 0=opaque, 255=transparent)."""
    c = (hex_color or "#FFFFFF").strip().lstrip("#")
    if len(c) != 6:
        c = "FFFFFF"
    r, g, b = c[0:2], c[2:4], c[4:6]
    return f"&H{alpha:02X}{b}{g}{r}".upper()


def _escape_ass(text: str) -> str:
    return (
        (text or "")
        .replace("\\", "\\\\")
        .replace("{", "(")
        .replace("}", ")")
        .replace("\r", "")
        .replace("\n", "\\N")
    )


def _format_ass_time(seconds: float) -> str:
    h = int(seconds // 3600)
    m = int((seconds % 3600) // 60)
    s = seconds % 60
    return f"{h}:{m:02d}:{s:05.2f}"


def resolve_font_file(font_name: str, fonts_dir: Path | None = None) -> str | None:
    """Look up a font file matching font_name in data/fonts/ first, then system fontconfig."""
    import subprocess
    search_dir = fonts_dir or Path(get_settings().fonts_dir)
    needle = "".join(ch for ch in (font_name or "").lower() if ch.isalnum())
    if search_dir.exists() and needle:
        for ext in ("*.otf", "*.ttf", "*.OTF", "*.TTF"):
            for f in sorted(search_dir.glob(ext)):
                stem = "".join(ch for ch in f.stem.lower() if ch.isalnum())
                if needle in stem or stem in needle:
                    return str(f.resolve())
    try:
        res = subprocess.run(
            ["fc-match", "-f", "%{file}|%{family}", font_name],
            capture_output=True, text=True, timeout=2, check=False,
        )
        if res.returncode == 0 and "|" in res.stdout:
            fpath, fam = res.stdout.strip().split("|", 1)
            fam_norm = "".join(ch for ch in fam.lower() if ch.isalnum())
            if fpath and os.path.exists(fpath):
                # Prefer exact match if found; otherwise return system fallback file
                if not needle or needle in fam_norm:
                    return fpath
                return fpath
    except Exception:
        pass
    return None


def generate_ass_document(
    layers: list[ActiveCgLayer],
    width: int = 1920,
    height: int = 1080,
    tz_name: str = "Asia/Ho_Chi_Minh",
    now_dt: datetime | None = None,
    font_name: str = "DejaVu Sans",
    exclude_types: set[str] | None = None,
) -> str:
    """Generate a UTF-8 ASS v4+ broadcast graphics document supporting Vietnamese text,
    clock badge, scrolling ticker, lower-third, and breaking news banners."""
    try:
        tz = ZoneInfo(tz_name)
    except Exception:
        tz = ZoneInfo("UTC")
    now = (now_dt or datetime.now(tz)).astimezone(tz)
    excluded = exclude_types or set()

    header = f"""[Script Info]
Title: 247stream Dynamic Broadcast CG
ScriptType: v4.00+
PlayResX: {width}
PlayResY: {height}
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,{font_name},34,&H00FFFFFF,&H000000FF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,2,1,7,0,0,0,1
Style: Box,{font_name},10,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,0,0,7,0,0,0,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events: list[str] = []
    start = "0:00:00.00"
    end = "9:59:59.00"

    def rect_event(layer_idx: int, x: int, y: int, w: int, h: int, hex_bg: str, alpha: int = 24) -> str:
        col = _hex_to_ass_color(hex_bg, alpha)
        return (
            f"Dialogue: {layer_idx},{start},{end},Box,,0,0,0,,"
            f"{{\\pos({x},{y})\\an7\\1c{col}\\1a&H{alpha:02X}&\\p1}}m 0 0 l {w} 0 l {w} {h} l 0 {h}{{\\p0}}"
        )

    for layer in sorted(layers, key=lambda l: l.layer_index):
        if not layer.is_visible or layer.cg_type in excluded:
            continue
        cfg = layer.config or {}
        li = max(1, layer.layer_index) * 10
        x, y = layer.position_x, layer.position_y

        if layer.cg_type == "clock":
            fmt = str(cfg.get("format") or "%H:%M:%S")
            if cfg.get("show_date"):
                fmt = "%d/%m %H:%M:%S"
            time_str = _escape_ass(now.strftime(fmt))
            fs = int(cfg.get("font_size") or 24)
            fg = _hex_to_ass_color(str(cfg.get("color") or "#FFFFFF"), 0)
            fn = _escape_ass(str(cfg.get("font_name") or font_name))
            events.append(
                f"Dialogue: {li + 1},{start},{end},Default,,0,0,0,,"
                f"{{\\pos({x},{height - y})\\an1\\fn{fn}\\fs{fs}\\1c{fg}\\bord0\\shad2\\4c&H40000000&}}{time_str}"
            )

        elif layer.cg_type == "lower_third":
            title = _escape_ass(str(cfg.get("title") or ""))
            subtitle = _escape_ass(str(cfg.get("subtitle") or ""))
            accent = str(cfg.get("accent_color") or "#2563EB")
            bg = str(cfg.get("bg_color") or "#0F172A")
            fg = _hex_to_ass_color(str(cfg.get("color") or "#FFFFFF"), 0)
            fs = int(cfg.get("font_size") or 38)
            w = layer.width if layer.width > 100 else 820
            h = layer.height if layer.height > 60 else 128
            fade = "{\\fad(250,250)}"
            events.append(rect_event(li, x, y, 14, h, accent, 0))
            events.append(rect_event(li, x + 14, y, w - 14, h, bg, 32))
            events.append(
                f"Dialogue: {li + 1},{start},{end},Default,,0,0,0,,"
                f"{fade}{{\\pos({x + 38},{y + 18})\\an7\\fs{fs}\\1c{fg}\\b1}}{title}"
            )
            if subtitle:
                events.append(
                    f"Dialogue: {li + 1},{start},{end},Default,,0,0,0,,"
                    f"{fade}{{\\pos({x + 38},{y + 24 + fs + 10})\\an7\\fs{max(20, fs - 10)}\\1c&H00E2E8F0&\\b0}}{subtitle}"
                )

        elif layer.cg_type == "breaking_news":
            label = _escape_ass(str(cfg.get("label") or "TIN KHẨN"))
            text = _escape_ass(str(cfg.get("text") or ""))
            accent = str(cfg.get("accent_color") or "#DC2626")
            fg = _hex_to_ass_color(str(cfg.get("color") or "#FFFFFF"), 0)
            fs = int(cfg.get("font_size") or 32)
            w = layer.width if layer.width > 200 else 1280
            h = layer.height if layer.height > 40 else 72
            lbl_w = max(180, len(label) * int(fs * 0.65) + 40)
            events.append(rect_event(li, x, y, lbl_w, h, accent, 0))
            events.append(rect_event(li, x + lbl_w, y, w - lbl_w, h, "#FFFFFF", 12))
            events.append(
                f"Dialogue: {li + 1},{start},{end},Default,,0,0,0,,"
                f"{{\\pos({x + lbl_w // 2},{y + h // 2})\\an5\\fs{fs}\\1c{fg}\\b1}}{label}"
            )
            events.append(
                f"Dialogue: {li + 1},{start},{end},Default,,0,0,0,,"
                f"{{\\pos({x + lbl_w + 24},{y + h // 2})\\an4\\fs{fs}\\1c&H000F172A&\\b1}}{text}"
            )

        elif layer.cg_type == "ticker":
            text = _escape_ass(str(cfg.get("text") or ""))
            label = _escape_ass(str(cfg.get("label") or "TIN MỚI"))
            accent = str(cfg.get("accent_color") or "#E11D48")
            bg = str(cfg.get("bg_color") or "#0F172A")
            fg = _hex_to_ass_color(str(cfg.get("color") or "#FFFFFF"), 0)
            fs = int(cfg.get("font_size") or 30)
            h = layer.height if layer.height > 36 else 64
            ty = layer.position_y if layer.position_y > 0 else height - h
            lbl_w = 180
            # Background bar & label pill
            events.append(rect_event(li, 0, ty, width, h, bg, 26))
            events.append(rect_event(li + 2, 0, ty, lbl_w, h, accent, 0))
            events.append(
                f"Dialogue: {li + 3},{start},{end},Default,,0,0,0,,"
                f"{{\\pos({lbl_w // 2},{ty + h // 2})\\an5\\fs{max(20, fs - 4)}\\1c{fg}\\b1}}{label}"
            )
            # Scroll ticker cleanly across the bar via \move clipped behind label pill
            scroll_text = f"{text}    •    {text}"
            speed = max(60, int(cfg.get("speed") or 140))
            travel = width + max(600, len(scroll_text) * int(fs * 0.55))
            dur = max(8.0, travel / speed)
            t_start = _format_ass_time(0)
            t_end = _format_ass_time(dur)
            events.append(
                f"Dialogue: {li + 1},{t_start},{t_end},Default,,0,0,0,,"
                f"{{\\clip({lbl_w},{ty},{width},{ty + h})\\move({width},{ty + h // 2},{-travel + width},{ty + h // 2})\\an4\\fs{fs}\\1c{fg}\\b0}}{scroll_text}"
            )

    return header + "\n".join(events) + "\n"


def _row_to_layer(row: CgTemplate) -> ActiveCgLayer:
    try:
        cfg = json.loads(row.config_json or "{}")
    except json.JSONDecodeError:
        cfg = {}
    try:
        anim = json.loads(row.animation_spec or "{}")
    except json.JSONDecodeError:
        anim = {}
    return ActiveCgLayer(
        id=row.id,
        name=row.name,
        cg_type=row.cg_type,
        backend=row.backend,
        layer_index=row.layer_index,
        position_x=row.position_x,
        position_y=row.position_y,
        width=row.width,
        height=row.height,
        config=cfg,
        animation=anim,
        cached_asset_path=row.cached_asset_path,
        is_visible=row.is_visible,
    )


class NativeCgManager:
    """Maintains atomic active_cg.ass, clock updates, and cached overlay files for FFmpeg."""

    name = "native"

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._ticker_thread: threading.Thread | None = None

    @property
    def ass_path(self) -> Path:
        return get_settings().cg_runtime_dir / "active_cg.ass"

    @property
    def ticker_text_path(self) -> Path:
        return get_settings().cg_runtime_dir / "ticker.txt"

    @property
    def clock_text_path(self) -> Path:
        return get_settings().cg_runtime_dir / "clock.txt"

    @property
    def logo_link_path(self) -> Path:
        return get_settings().cg_runtime_dir / "logo_active.png"

    def sync_from_db(self) -> list[ActiveCgLayer]:
        settings = get_settings()
        with db_session() as db:
            rows = db.execute(select(CgTemplate).order_by(CgTemplate.layer_index)).scalars().all()
            w = int(get_setting(db, "master_width", settings.master_width))
            h = int(get_setting(db, "master_height", settings.master_height))
            tz_name = str(get_setting(db, "timezone", settings.timezone))
        layers = [_row_to_layer(r) for r in rows]
        self.apply_layers(layers, w, h, tz_name=tz_name)
        active_ids = [l.id for l in layers if l.is_visible]
        state_hub.update(active_cg_ids=active_ids)
        return layers

    def apply_layers(
        self,
        layers: list[ActiveCgLayer],
        width: int = 1920,
        height: int = 1080,
        tz_name: str = "Asia/Ho_Chi_Minh",
    ) -> None:
        with self._lock:
            self.ass_path.parent.mkdir(parents=True, exist_ok=True)
            ass_content = generate_ass_document(
                layers, width=width, height=height, tz_name=tz_name,
                exclude_types={"clock", "logo", "logo_live"},
            )
            tmp_ass = self.ass_path.with_suffix(".ass.tmp")
            tmp_ass.write_text(ass_content, encoding="utf-8")
            os.replace(tmp_ass, self.ass_path)

            # Update reloadable drawtext files for live text zero-latency updates
            try:
                tz = ZoneInfo(tz_name)
            except Exception:
                tz = ZoneInfo("UTC")
            clock_layer = next((l for l in layers if l.cg_type == "clock" and l.is_visible), None)
            clock_val = ""
            if clock_layer:
                fmt = str(clock_layer.config.get("format") or "%H:%M:%S")
                if clock_layer.config.get("show_date"):
                    fmt = "%d/%m %H:%M:%S"
                clock_val = datetime.now(tz).strftime(fmt)
            tmp_clk = self.clock_text_path.with_suffix(".tmp")
            tmp_clk.write_text(clock_val, encoding="utf-8")
            os.replace(tmp_clk, self.clock_text_path)

            ticker_layer = next((l for l in layers if l.cg_type == "ticker" and l.is_visible), None)
            ticker_val = str(ticker_layer.config.get("text") or "") if ticker_layer else ""
            tmp_tk = self.ticker_text_path.with_suffix(".tmp")
            tmp_tk.write_text(ticker_val, encoding="utf-8")
            os.replace(tmp_tk, self.ticker_text_path)

    def clear(self) -> None:
        self.apply_layers([], 1920, 1080)

    def start_clock_updater(self) -> None:
        if self._ticker_thread and self._ticker_thread.is_alive():
            return
        self._stop_event.clear()
        self._ticker_thread = threading.Thread(
            target=self._clock_loop, daemon=True, name="cg-clock-updater"
        )
        self._ticker_thread.start()

    def stop_clock_updater(self) -> None:
        self._stop_event.set()

    def _clock_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.sync_from_db()
            except Exception:
                pass
            self._stop_event.wait(1.0)


def send_zmq_command(target: str, command: str, arg: str = "") -> bool:
    """Send live filter command to FFmpeg zmq filter (best-effort, zero restart)."""
    try:
        import zmq  # type: ignore

        ctx = zmq.Context.instance()
        sock = ctx.socket(zmq.REQ)
        sock.setsockopt(zmq.RCVTIMEO, 500)
        sock.setsockopt(zmq.SNDTIMEO, 500)
        sock.setsockopt(zmq.LINGER, 0)
        sock.connect(get_settings().zmq_url)
        msg = f"{target} {command} {arg}".strip()
        sock.send_string(msg)
        sock.recv_string()
        sock.close()
        return True
    except Exception:
        return False


native_cg_manager = NativeCgManager()
