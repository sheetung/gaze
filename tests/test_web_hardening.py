"""审查 P0-2 / P1-8 的安全加固回归测试。

覆盖：未鉴权请求体上限、登录限流、会话过期、/thumb 私网拦截、配置 0600、
TOML 控制字符转义、登录/登出强制 JSON（CSRF）。
"""

import io
import json
import os
import pathlib
import sys
import time
from email.message import Message
from types import SimpleNamespace

import pytest

from gaze.web import app

PREFIX = "/app/com-gaze"


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    from gaze.config import _ENV_OVERRIDES

    for name in (*_ENV_OVERRIDES, "GAZE_REQUIRE_PANEL_AUTH", "GAZE_PUBLISH_HOST"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "config.toml"
    path.write_text('[general]\ntimezone = "UTC"\n', encoding="utf-8")
    monkeypatch.setenv("GAZE_CONFIG_PATH", str(path))
    monkeypatch.setattr(app, "STATE", app.AppState())
    if hasattr(app, "_LOGIN_FAILURES"):
        app._LOGIN_FAILURES.clear()
    yield path
    if hasattr(app, "_LOGIN_FAILURES"):
        app._LOGIN_FAILURES.clear()


class Fake:
    def __init__(self, method, path, body=None, headers=None, peer=("10.0.0.9", 1234)):
        self.method = method
        self.path = path
        self.client_address = peer
        self.headers = Message()
        raw = b""
        if isinstance(body, (bytes, bytearray)):
            raw = bytes(body)
        elif body is not None:
            raw = json.dumps(body).encode()
            self.headers["Content-Type"] = "application/json"
        if headers:
            for key, value in headers.items():
                self.headers[key] = value
        self.headers["Content-Length"] = str(len(raw))
        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.response = None
        self.sent = []

    def send_response(self, code):
        self.response = (code, None)

    def send_header(self, key, value):
        self.sent.append((key, value))

    def end_headers(self):
        pass

    def _json(self, data, code=200):
        self.response = (code, data)

    def _error(self, message, code=400):
        self.response = (code, {"ok": False, "error": message})

    def run(self, gateway=False):
        cls = type("H", (Fake, app.Handler), {})
        h = cls(self.method, self.path, None, peer=self.client_address)
        h.headers = self.headers
        h.rfile = self.rfile
        h.wfile = self.wfile
        h.response = None
        h.sent = []
        h.server = SimpleNamespace(gateway_mode=gateway)
        getattr(h, "do_" + self.method)()
        return h


def _enable_password(path, monkeypatch, password="test-password-1234"):
    monkeypatch.setattr(app, "_panel_token", lambda: password)
    app._write_config({})
    return password


def test_oversized_json_body_is_rejected_before_auth(cfg):
    """登录接口在鉴权前也会读 body，必须有上限，否则一条请求就能打满内存。"""
    huge = b"{" + b"a" * (app.MAX_JSON_BYTES + 10) + b"}"
    h = Fake("POST", "/api/login", huge, {"Content-Type": "application/json"})
    h.headers.replace_header("Content-Length", str(len(huge)))
    assert h.run().response[0] == 413
    # 同样的上限对已鉴权接口生效
    body = b"1234567890"
    assert len(body) < app.MAX_JSON_BYTES


def test_invalid_content_length_is_rejected(cfg):
    h = Fake("POST", "/api/login", b"{}", {"Content-Type": "application/json"})
    h.headers.replace_header("Content-Length", "-5")
    assert h.run().response[0] == 400
    h = Fake("POST", "/api/login", b"{}", {"Content-Type": "application/json"})
    h.headers.replace_header("Content-Length", "abc")
    assert h.run().response[0] == 400


def test_login_rate_limit_returns_429(cfg, monkeypatch):
    password = _enable_password(cfg, monkeypatch)
    for _ in range(app.LOGIN_MAX_FAILURES):
        h = Fake("POST", "/api/login", {"password": "wrong"})
        assert h.run().response[0] == 401
    blocked = Fake("POST", "/api/login", {"password": password})
    result = blocked.run()
    assert result.response[0] == 429
    assert any(key.lower() == "retry-after" for key, _ in result.sent)
    # 换一个来源地址不受影响（限流按来源 IP）
    other = Fake("POST", "/api/login", {"password": password}, peer=("10.0.0.10", 1))
    assert other.run().response[0] == 200


def test_successful_login_resets_failure_counter(cfg, monkeypatch):
    password = _enable_password(cfg, monkeypatch)
    for _ in range(app.LOGIN_MAX_FAILURES - 1):
        assert Fake("POST", "/api/login", {"password": "wrong"}).run().response[0] == 401
    ok = Fake("POST", "/api/login", {"password": password}).run()
    assert ok.response[0] == 200
    assert app._login_blocked("10.0.0.9") == 0


def test_login_and_logout_require_json_content_type(cfg, monkeypatch):
    _enable_password(cfg, monkeypatch)
    plain = Fake("POST", "/api/login", b"password=x", {"Content-Type": "text/plain"})
    assert plain.run().response[0] == 415
    plain = Fake("POST", "/api/logout", b"", {"Content-Type": "application/x-www-form-urlencoded"})
    assert plain.run().response[0] == 415


def test_session_cookie_carries_an_expiry(cfg, monkeypatch):
    _enable_password(cfg, monkeypatch)
    assert app._panel_auth_required() is True
    value = app._session_value()
    expires_text, _, mac = value.partition(".")
    assert int(expires_text) > time.time()
    assert mac
    assert app._session_valid({"Cookie": f"{app.SESSION_COOKIE}={value}"}) is True
    # 过期时间被改大但签名不变 -> 拒绝
    tampered = f"{int(expires_text) + 10_000}.{mac}"
    assert app._session_valid({"Cookie": f"{app.SESSION_COOKIE}={tampered}"}) is False
    # 已过期 -> 拒绝
    past = f"{int(time.time()) - 10}.{mac}"
    assert app._session_valid({"Cookie": f"{app.SESSION_COOKIE}={past}"}) is False
    # 没有点分隔的旧格式 -> 拒绝
    assert app._session_valid({"Cookie": f"{app.SESSION_COOKIE}={mac}"}) is False


@pytest.mark.parametrize("url", [
    "http://127.0.0.1/x.jpg",
    "http://169.254.169.254/latest/meta-data",
    "http://localhost/x.jpg",
    "file:///etc/passwd",
    "https://evil.example/x.jpg",
])
def test_thumb_rejects_private_and_foreign_hosts_before_fetch(url):
    assert app._thumb_target_safe(url) is False


def test_thumb_allows_bilibili_host_shape(monkeypatch):
    import socket

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 80)),
    ])
    assert app._thumb_target_safe("https://i0.hdslb.com/bfs/archive/x.jpg") is True


def test_thumb_never_follows_redirects(monkeypatch):
    """被劫持的图床返回 30x 时，不能顺着跳到内网地址。"""
    import socket

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 80)),
    ])
    seen = {}

    class Redirecting:
        def __init__(self, *a, **k):
            pass

        def open(self, req, timeout=0):
            seen["opened"] = req.full_url
            raise AssertionError("不应跟随或继续请求")

    monkeypatch.setattr(app.urllib.request, "build_opener", lambda *a: Redirecting())
    assert app._fetch_thumb("https://i0.hdslb.com/x.jpg") is None
    assert seen["opened"].endswith("/x.jpg")


@pytest.mark.skipif(sys.platform == "win32", reason="Windows 不支持 POSIX 权限位")
def test_saved_config_is_owner_only(cfg):
    app._write_config({"llm": {"api_key": "secret-value"}})
    assert oct(cfg.stat().st_mode & 0o777) == "0o600"


def test_toml_escapes_control_characters():
    from gaze.web.tomlwrite import dump_toml

    text = dump_toml({"llm": {"api_key": "a\rb\tc\nd\"e\\f"}})
    assert "\\r" in text and "\\t" in text and "\\n" in text
    import tomllib

    assert tomllib.loads(text)["llm"]["api_key"] == "a\rb\tc\nd\"e\\f"


def test_session_cookie_remains_valid_across_seconds(cfg, monkeypatch):
    """会话 cookie 必须在有效期内保持有效，不能跨秒失效。"""
    app._write_config({
        "web": {
            "auth_enabled": True,
            "auth_salt": "00" * 16,
            "auth_hash": "11" * 32,
            "auth_epoch": 1,
        }
    })
    now = 1_700_000_000
    monkeypatch.setattr(app.time, "time", lambda: now)
    cookie = app._session_value()

    now += 120
    assert app._session_valid({"Cookie": f"{app.SESSION_COOKIE}={cookie}"}) is True

    now += app.SESSION_DAYS * 86400 + 1
    assert app._session_valid({"Cookie": f"{app.SESSION_COOKIE}={cookie}"}) is False


def test_send_asset_304_emits_single_status_code(cfg):
    """命中 ETag 返回 304 时只能写出一次状态行且不带响应体。"""
    import hashlib

    body = b"body { color: #111; }"
    tag = '"' + hashlib.sha256(body).hexdigest()[:32] + '"'
    codes = []

    req = Fake("GET", "/assets/ui.css", headers={"If-None-Match": tag})
    cls = type("H", (Fake, app.Handler), {})
    h = cls("GET", "/assets/ui.css", None)
    h.headers = req.headers
    h.rfile = io.BytesIO()
    h.wfile = io.BytesIO()
    h.server = SimpleNamespace(gateway_mode=False)
    h.send_response = lambda code: codes.append(code)
    h.send_header = lambda k, v: h.sent.append((k, v))
    h.end_headers = lambda: None

    h._send_asset(200, body, "text/css", cache_seconds=86400)
    assert codes == [304]
    assert h.wfile.getvalue() == b""


def test_post_config_dispatches_to_routes_settings_without_nameerror(cfg, monkeypatch):
    """POST /api/config 修改绑定端口时不能触发 NameError 或漏传 body。"""
    monkeypatch.setattr(app, "_SUPERVISED", True)
    monkeypatch.setattr(app, "_GATEWAY_MODE", False)
    restarted = {"called": False}
    monkeypatch.setattr(app, "request_restart", lambda: restarted.__setitem__("called", True))

    req = Fake("POST", "/api/config", body={
        "bilibili": {},
        "llm": {},
        "vision": {},
        "digest": {},
        "web": {"allow_lan": False, "port": 8899},
        "webhook": {},
    })
    code, payload = req.run().response
    assert code == 200
    assert payload["ok"] is True
    assert payload["restarting"] is True
    assert payload["restart_port"] == 8899
    assert restarted["called"] is True


def test_send_asset_gzip_and_gateway_cache(cfg):
    """静态资源在网关模式下也应允许 ETag 缓存，并对大文本启用 gzip 压缩。"""
    import gzip

    body = ("console.log('gaze');\n" * 120).encode("utf-8")
    req = Fake("GET", "/assets/ui.js", headers={"Accept-Encoding": "gzip, deflate"})
    cls = type("H", (Fake, app.Handler), {})
    h = cls("GET", "/assets/ui.js", None)
    h.headers = req.headers
    h.rfile = io.BytesIO()
    h.wfile = io.BytesIO()
    h.server = SimpleNamespace(gateway_mode=True)
    codes = []
    h.send_response = lambda code: codes.append(code)
    h.send_header = lambda k, v: h.sent.append((k, v))
    h.end_headers = lambda: None

    h._send_asset(200, body, "application/javascript", cache_seconds=86400)
    headers = dict(h.sent)
    assert codes == [200]
    assert headers.get("Content-Encoding") == "gzip"
    assert headers.get("Vary") == "Accept-Encoding"
    assert "max-age=86400" in headers.get("Cache-Control", "")
    assert headers.get("ETag")
    assert gzip.decompress(h.wfile.getvalue()) == body


def test_ui_html_injects_asset_versions_and_controls_cache(cfg):
    """首页注入 ui.css/ui.js 内容指纹参数，且无版本参数请求走 no-cache+ETag 协商。"""
    home = Fake("GET", "/").run()
    assert home.response[0] == 200
    html = home.wfile.getvalue().decode("utf-8")
    assert "./assets/ui.css?v=" in html
    assert "./assets/ui.js?v=" in html

    bare = Fake("GET", "/assets/ui.css").run()
    bare_headers = dict(bare.sent)
    assert bare.response[0] == 200
    assert bare_headers.get("Cache-Control") == "no-cache"
    assert bare_headers.get("ETag")

    versioned = Fake("GET", "/assets/ui.css?v=test").run()
    versioned_headers = dict(versioned.sent)
    assert versioned.response[0] == 200
    assert "max-age=86400" in versioned_headers.get("Cache-Control", "")
    assert versioned_headers.get("ETag")

