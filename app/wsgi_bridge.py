from __future__ import annotations

import asyncio
import atexit
import os
import queue
import threading
from typing import Any, Callable, Iterable


class _WsgiToAsgiAdapter:
    """Zero-dependency WSGI-to-ASGI bridge so `gunicorn app:app --bind 0.0.0.0:$PORT`
    (default sync worker on Altare) runs the FastAPI ASGI app + lifespan cleanly."""

    def __init__(self, asgi_app: Any) -> None:
        self._asgi_app = asgi_app
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._started_pid: int | None = None
        self._lifespan_recv_q: asyncio.Queue | None = None
        self._lifespan_done: threading.Event = threading.Event()
        self._lifespan_ready: threading.Event = threading.Event()
        self._lifespan_error: BaseException | None = None

    def _ensure_started(self) -> asyncio.AbstractEventLoop:
        pid = os.getpid()
        if self._started_pid == pid and self._loop is not None and self._loop.is_running():
            return self._loop
        with self._lock:
            if self._started_pid == pid and self._loop is not None and self._loop.is_running():
                return self._loop
            self._lifespan_ready.clear()
            self._lifespan_done.clear()
            self._lifespan_error = None

            loop = asyncio.new_event_loop()
            self._loop = loop
            self._started_pid = pid

            def _run_loop() -> None:
                asyncio.set_event_loop(loop)
                loop.run_forever()

            t = threading.Thread(target=_run_loop, daemon=True, name="wsgi-asgi-loop")
            t.start()
            self._thread = t

            async def _run_lifespan() -> None:
                recv_q: asyncio.Queue = asyncio.Queue()
                self._lifespan_recv_q = recv_q
                await recv_q.put({"type": "lifespan.startup"})

                async def receive():
                    return await recv_q.get()

                async def send(message: dict[str, Any]):
                    mtype = message.get("type")
                    if mtype == "lifespan.startup.complete":
                        self._lifespan_ready.set()
                    elif mtype == "lifespan.startup.failed":
                        self._lifespan_error = RuntimeError(message.get("message", "ASGI startup failed"))
                        self._lifespan_ready.set()
                    elif mtype in ("lifespan.shutdown.complete", "lifespan.shutdown.failed"):
                        self._lifespan_done.set()

                try:
                    await self._asgi_app({"type": "lifespan", "asgi": {"version": "3.0"}}, receive, send)
                except BaseException as exc:
                    if not self._lifespan_ready.is_set():
                        self._lifespan_error = exc
                        self._lifespan_ready.set()
                    self._lifespan_done.set()

            asyncio.run_coroutine_threadsafe(_run_lifespan(), loop)
            self._lifespan_ready.wait(timeout=20.0)
            if self._lifespan_error is not None:
                raise self._lifespan_error
            atexit.register(self._shutdown)
            return loop

    def _shutdown(self) -> None:
        loop = self._loop
        recv_q = self._lifespan_recv_q
        if loop and loop.is_running() and recv_q is not None and not self._lifespan_done.is_set():
            asyncio.run_coroutine_threadsafe(recv_q.put({"type": "lifespan.shutdown"}), loop)
            self._lifespan_done.wait(timeout=5.0)
            loop.call_soon_threadsafe(loop.stop)

    def __call__(self, environ: dict[str, Any], start_response: Callable) -> Iterable[bytes]:
        loop = self._ensure_started()

        method = environ.get("REQUEST_METHOD", "GET").upper()
        path = environ.get("PATH_INFO", "/")
        raw_path = path.encode("latin-1")
        query_string = environ.get("QUERY_STRING", "").encode("latin-1")
        scheme = environ.get("wsgi.url_scheme", "http")
        server_name = environ.get("SERVER_NAME", "127.0.0.1")
        server_port = int(environ.get("SERVER_PORT", "80") or 80)
        remote_addr = environ.get("REMOTE_ADDR", "127.0.0.1")
        remote_port = int(environ.get("REMOTE_PORT", "0") or 0)

        headers: list[tuple[bytes, bytes]] = []
        for k, v in environ.items():
            if k.startswith("HTTP_"):
                name = k[5:].replace("_", "-").lower().encode("latin-1")
                headers.append((name, str(v).encode("latin-1")))
            elif k == "CONTENT_TYPE" and v:
                headers.append((b"content-type", str(v).encode("latin-1")))
            elif k == "CONTENT_LENGTH" and v:
                headers.append((b"content-length", str(v).encode("latin-1")))

        content_length_raw = environ.get("CONTENT_LENGTH", "")
        body_bytes = b""
        if content_length_raw:
            try:
                length = int(content_length_raw)
                if length > 0:
                    body_bytes = environ["wsgi.input"].read(length)
            except (ValueError, KeyError):
                body_bytes = b""
        elif method in ("POST", "PUT", "PATCH"):
            try:
                body_bytes = environ["wsgi.input"].read() or b""
            except Exception:
                body_bytes = b""

        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": environ.get("SERVER_PROTOCOL", "HTTP/1.1").split("/")[-1],
            "method": method,
            "scheme": scheme,
            "path": path,
            "raw_path": raw_path,
            "query_string": query_string,
            "root_path": environ.get("SCRIPT_NAME", ""),
            "headers": headers,
            "client": (remote_addr, remote_port),
            "server": (server_name, server_port),
        }

        out_q: queue.Queue = queue.Queue()
        request_sent = False

        async def _drive() -> None:
            async def receive() -> dict[str, Any]:
                nonlocal request_sent
                if not request_sent:
                    request_sent = True
                    return {"type": "http.request", "body": body_bytes, "more_body": False}
                await asyncio.sleep(0)
                return {"type": "http.disconnect"}

            async def send(message: dict[str, Any]) -> None:
                mtype = message.get("type")
                if mtype == "http.response.start":
                    status_code = int(message["status"])
                    raw_headers = [
                        (hk.decode("latin-1"), hv.decode("latin-1"))
                        for hk, hv in message.get("headers", [])
                    ]
                    out_q.put(("start", status_code, raw_headers))
                elif mtype == "http.response.body":
                    chunk = message.get("body", b"")
                    if chunk:
                        out_q.put(("body", chunk))
                    if not message.get("more_body", False):
                        out_q.put(("end", None))

            try:
                await self._asgi_app(scope, receive, send)
            except BaseException as exc:
                out_q.put(("error", exc))
            finally:
                out_q.put(("done", None))

        asyncio.run_coroutine_threadsafe(_drive(), loop)

        started = False
        _status_reasons = {
            200: "OK", 201: "Created", 204: "No Content",
            301: "Moved Permanently", 302: "Found", 304: "Not Modified", 307: "Temporary Redirect",
            400: "Bad Request", 401: "Unauthorized", 403: "Forbidden", 404: "Not Found",
            405: "Method Not Allowed", 409: "Conflict", 422: "Unprocessable Entity",
            500: "Internal Server Error", 501: "Not Implemented", 502: "Bad Gateway", 503: "Service Unavailable",
        }
        while True:
            item = out_q.get()
            kind = item[0]
            if kind == "start":
                code, hdrs = item[1], item[2]
                reason = _status_reasons.get(code, "OK")
                start_response(f"{code} {reason}", hdrs)
                started = True
            elif kind == "body":
                yield item[1]
            elif kind == "error":
                exc = item[1]
                if not started:
                    start_response("500 Internal Server Error", [("Content-Type", "text/plain; charset=utf-8")])
                    yield f"Internal Server Error: {exc}".encode("utf-8")
                break
            elif kind in ("end", "done"):
                if not started:
                    start_response("500 Internal Server Error", [("Content-Type", "text/plain; charset=utf-8")])
                break


def wrap_asgi_for_wsgi(asgi_app: Any) -> _WsgiToAsgiAdapter:
    return _WsgiToAsgiAdapter(asgi_app)
