from __future__ import annotations

import io
import json

from app.wsgi_bridge import wrap_asgi_for_wsgi


def test_wsgi_bridge_serves_fastapi_health_and_login(app_client):
    _client, _settings = app_client
    from app.main import app as fastapi_app

    wsgi = wrap_asgi_for_wsgi(fastapi_app)
    captured: dict = {}

    def call_wsgi(method: str, path: str, body: bytes = b"", content_type: str = "", cookie: str = ""):
        headers_out = []

        def start_response(status, headers):
            captured["status"] = status
            headers_out.extend(headers)

        environ = {
            "REQUEST_METHOD": method,
            "PATH_INFO": path,
            "QUERY_STRING": "",
            "SERVER_PROTOCOL": "HTTP/1.1",
            "SERVER_NAME": "127.0.0.1",
            "SERVER_PORT": "32100",
            "REMOTE_ADDR": "127.0.0.1",
            "wsgi.url_scheme": "http",
            "wsgi.input": io.BytesIO(body),
            "CONTENT_LENGTH": str(len(body)) if body else "",
            "CONTENT_TYPE": content_type,
        }
        if cookie:
            environ["HTTP_COOKIE"] = cookie
        data = b"".join(wsgi(environ, start_response))
        return captured["status"], headers_out, data

    status, _hdrs, data = call_wsgi("GET", "/healthz")
    assert status.startswith("200")
    assert json.loads(data)["status"] == "ok"

    payload = json.dumps({"username": "admin", "password": "Admin@123"}).encode("utf-8")
    status, hdrs, data = call_wsgi("POST", "/api/auth/login", payload, "application/json")
    assert status.startswith("200")
    assert json.loads(data)["role"] == "admin"
    cookie_hdr = next(v for k, v in hdrs if k.lower() == "set-cookie")
    cookie_pair = cookie_hdr.split(";", 1)[0]

    status, _hdrs, data = call_wsgi("GET", "/api/system/state", cookie=cookie_pair)
    assert status.startswith("200")
    assert "on_air_state" in json.loads(data)

    # Ensure shutdown helper runs cleanly
    wsgi._shutdown()
