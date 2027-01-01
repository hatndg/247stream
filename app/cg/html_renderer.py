from __future__ import annotations

import asyncio
from pathlib import Path

from app.config import get_settings


def playwright_available() -> bool:
    try:
        import playwright  # type: ignore  # noqa: F401
        return True
    except ImportError:
        return False


def render_html_to_png_ondemand(
    template_id: int,
    html_source: str,
    width: int = 1920,
    height: int = 1080,
) -> Path:
    """Render an HTML/CSS/JS graphic template to a transparent PNG in data/cg_cache/ on-demand.
    Spins up Chromium only for this single capture and immediately shuts it down (~0% steady CPU)."""
    if not playwright_available():
        raise RuntimeError(
            "Chưa cài Playwright cho chế độ render HTML on-demand. "
            "Chạy: pip install playwright && playwright install chromium (hoặc tiếp tục dùng CG Native siêu nhẹ)."
        )

    out_path = Path(get_settings().cg_cache_dir) / f"cg_html_{template_id}.png"
    out_path.parent.mkdir(parents=True, exist_ok=True)

    # Wrap partial HTML snippets in transparent viewport
    if "<html" not in html_source.lower():
        doc = f"""<!doctype html>
<html>
<head>
<meta charset="utf-8">
<style>
  html, body {{
    margin: 0; padding: 0; width: {width}px; height: {height}px;
    background: transparent !important; overflow: hidden;
    font-family: "DejaVu Sans", "Liberation Sans", sans-serif;
  }}
</style>
</head>
<body>{html_source}</body>
</html>"""
    else:
        doc = html_source

    async def _capture():
        from playwright.async_api import async_playwright  # type: ignore

        async with async_playwright() as p:
            browser = await p.chromium.launch(headless=True)
            page = await browser.new_page(viewport={"width": width, "height": height})
            await page.set_content(doc, wait_until="networkidle")
            await page.screenshot(path=str(out_path), omit_background=True)
            await browser.close()

    asyncio.run(_capture())
    return out_path


class HtmlLiveBackendStub:
    """Extension hook for future CG_BACKEND=html_live deployments on 4+ vCPU VPS servers."""

    name = "html_live"

    def is_supported(self) -> bool:
        return playwright_available()
