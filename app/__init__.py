"""247stream Broadcast Playout System (pure Python).

Supports both:
- `gunicorn app:app --bind 0.0.0.0:$PORT` (default sync WSGI worker on Altare)
- `python run.py` / `uvicorn app.main:app` (native ASGI + WebSocket)
"""
from __future__ import annotations

import os

__version__ = "2.0.0"

_cached_wsgi_app = None


def __getattr__(name: str):
    global _cached_wsgi_app
    if name == "app":
        if _cached_wsgi_app is None:
            from app.main import app as fastapi_app
            from app.wsgi_bridge import wrap_asgi_for_wsgi

            adapter = wrap_asgi_for_wsgi(fastapi_app)
            # Start 24/7 playout immediately when gunicorn worker loads `app:app`
            if os.environ.get("WSGI_LAZY_START", "").lower() != "true":
                adapter._ensure_started()
            _cached_wsgi_app = adapter
        return _cached_wsgi_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
