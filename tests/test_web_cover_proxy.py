"""封面代理：https 页面不再直接加载 http 图片。

远程访问时页面走 HTTPS，而 B 站封面是 http://i0.hdslb.com/...，
浏览器会按「混合内容」拦掉，表现为图片空白（内网 http 访问则正常）。
"""

import base64
import hashlib
import json
import pathlib

import pytest

from gaze.web import app
from ui_source import panel_source as _panel_source, panel_root as _panel_root

PANEL_TOKEN_ENV = "GAZE_" + "PANEL_TOKEN"


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    from gaze.config import _ENV_OVERRIDES

    for name in (*_ENV_OVERRIDES, PANEL_TOKEN_ENV, "GAZE_REQUIRE_PANEL_AUTH", "GAZE_PUBLISH_HOST"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "config.toml"
    data_dir = (tmp_path / "data").as_posix()
    path.write_text(f'[general]\ntimezone = "UTC"\ndata_dir = "{data_dir}"\n', encoding="utf-8")
    monkeypatch.setenv("GAZE_CONFIG_PATH", str(path))
    monkeypatch.setattr(app, "STATE", app.AppState())
    yield path
    monkeypatch.setattr(app, "STATE", app.AppState())


class Fake:
    def __init__(self, path):
        self.path = path
        self.headers = {"Host": "panel.local"}
        self.rfile = None
        self.wfile = __import__("io").BytesIO()
        self.response = None
        self.sent = []

    def send_response(self, code):
        self.response = (code, None)

    def send_header(self, k, v):
        self.sent.append((k, v))

    def end_headers(self):
        pass

    def _send(self, code, body, content_type):
        self.response = (code, body)

    def _json(self, data, code=200):
        self.response = (code, data)

    def _error(self, msg, code=400):
        self.response = (code, {"ok": False, "error": msg})

    def run(self):
        cls = type("H", (Fake, app.Handler), {})
        h = cls(self.path)
        h.headers = self.headers
        h.wfile = self.wfile
        h.response = None
        h.sent = []
        h.do_GET()
        return h


@pytest.mark.parametrize("url", [
    "https://i0.hdslb.com/bfs/archive/abc.jpg",
    "http://i1.hdslb.com/bfs/archive/abc.jpg",
    "https://archive.biliimg.com/bfs/x.png",
])
def test_allows_only_bilibili_image_hosts(url):
    assert app._thumb_url_allowed(url) is True


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:8080/internal",
    "http://169.254.169.254/latest/meta-data",
    "https://evil.example/x.jpg",
    "file:///etc/passwd",
    "https://user:pw@i0.hdslb.com/x.jpg",
    "https://i0.hdslb.com:9999/x.jpg",
])
def test_rejects_anything_else(url):
    assert app._thumb_url_allowed(url) is False


def test_rejects_disallowed_host_via_route(cfg):
    h = Fake("/thumb?u=" + "http%3A%2F%2F127.0.0.1%3A9%2Fx").run()
    assert h.response[0] == 400


def test_missing_param_is_a_400(cfg):
    h = Fake("/thumb").run()
    assert h.response[0] == 400


def test_serves_cached_cover_with_browser_cache_header(cfg):
    from gaze.config import load_config

    c = load_config()
    url = "https://i0.hdslb.com/bfs/archive/cached.jpg"
    target = app._thumb_cache_path(c.cache_dir, url)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg")

    h = Fake("/thumb?u=" + urllib_quote(url)).run()
    assert h.response[0] == 200
    # _send_asset 直接写 wfile，测试里从缓冲读回
    assert h.wfile.getvalue() == b"\xff\xd8\xff\xe0fake-jpeg"
    headers = dict(h.sent)
    assert "max-age=86400" in headers.get("Cache-Control", "")


def test_fetch_failure_is_a_502(cfg, monkeypatch):
    monkeypatch.setattr(app, "_fetch_thumb", lambda url: None)
    url = "https://i0.hdslb.com/bfs/archive/missing.jpg"
    h = Fake("/thumb?u=" + urllib_quote(url)).run()
    assert h.response[0] == 502


def test_ui_uses_the_proxy_not_the_remote_url():
    root = pathlib.Path(__file__).resolve().parents[1]
    ui = _panel_source()
    assert 'src="./thumb?u=' in ui
    # 不能再把原始 B 站地址直接塞进 img
    assert 'src="\'\'+esc(it.cover)+\'"' not in ui


def urllib_quote(value: str) -> str:
    import urllib.parse

    return urllib.parse.quote(value, safe="")


@pytest.mark.parametrize("payload,expected_mime", [
    (b"\xff\xd8\xff\xe0jpeg-bytes", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\npng-bytes", "image/png"),
    (b"RIFF\x12\x00\x00\x00WEBPVP8 ", "image/webp"),
])
def test_thumb_detects_real_image_mime_even_when_os_maps_img_to_disk_image(
    cfg, monkeypatch, payload, expected_mime
):
    from gaze.config import load_config

    monkeypatch.setattr(
        app.mimetypes,
        "guess_type",
        lambda name: ("application/x-raw-disk-image", None) if str(name).endswith(".img") else (None, None),
    )
    c = load_config()
    url = "https://i0.hdslb.com/bfs/archive/cached.jpg"
    target = app._thumb_cache_path(c.cache_dir, url)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(payload)

    h = Fake("/thumb?u=" + urllib_quote(url) + "&v=2").run()
    assert h.response[0] == 200
    headers = dict(h.sent)
    assert headers.get("Content-Type") == expected_mime


def test_fetch_thumb_prefers_https_for_http_cover_urls(monkeypatch):
    import socket

    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 80)),
    ])
    seen = []

    class FakeResp:
        status = 200

        def __init__(self, final_url):
            self._url = final_url

        def geturl(self):
            return self._url

        def read(self, _limit):
            return b"\xff\xd8\xff\xe0ok"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class FakeOpener:
        def open(self, req, timeout=0):
            seen.append(req.full_url)
            return FakeResp(req.full_url)

    monkeypatch.setattr(app.urllib.request, "build_opener", lambda *a: FakeOpener())
    data = app._fetch_thumb("http://i0.hdslb.com/bfs/archive/a.jpg")
    assert data == b"\xff\xd8\xff\xe0ok"
    assert seen == ["https://i0.hdslb.com/bfs/archive/a.jpg"]


def test_thumb_target_safe_allows_fake_ip_for_bilibili_host_but_blocks_lan(monkeypatch):
    import socket

    def fake_dns(ip_str):
        monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **k: [
            (socket.AF_INET6 if ":" in ip_str else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip_str, 80)),
        ])

    fake_dns("198.18.0.42")
    assert app._thumb_target_safe("https://i0.hdslb.com/bfs/archive/a.jpg") is True

    for blocked in ("192.168.31.200", "10.0.0.1", "127.0.0.1", "169.254.169.254", "::ffff:192.168.1.1"):
        fake_dns(blocked)
        assert app._thumb_target_safe("https://i0.hdslb.com/bfs/archive/a.jpg") is False


def test_thumb_ssl_context_loads_certifi_bundle():
    import ssl

    ctx = app._thumb_ssl_context()
    assert isinstance(ctx, ssl.SSLContext)
