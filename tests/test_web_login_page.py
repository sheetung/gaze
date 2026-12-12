"""登录页 + cookie 会话：不再弹浏览器原生 Basic 对话框。"""

import base64
import json
import pathlib

import pytest

from gaze.web import app
from ui_source import panel_source as _panel_source, panel_root as _panel_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
PANEL_TOKEN_ENV = "GAZE_" + "PANEL_TOKEN"


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    from gaze.config import _ENV_OVERRIDES

    for name in (*_ENV_OVERRIDES, PANEL_TOKEN_ENV, "GAZE_REQUIRE_PANEL_AUTH", "GAZE_PUBLISH_HOST"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "config.toml"
    path.write_text('[general]\ntimezone = "UTC"\n', encoding="utf-8")
    monkeypatch.setenv("GAZE_CONFIG_PATH", str(path))
    monkeypatch.setattr(app, "STATE", app.AppState())
    yield path
    monkeypatch.setattr(app, "STATE", app.AppState())


class Fake:
    def __init__(self, method, path, body=None, headers=None):
        self.path = path
        self.headers = {"Host": "panel.local"}
        raw = b""
        if body is not None:
            raw = json.dumps(body).encode()
            self.headers["Content-Type"] = "application/json"
            self.headers["Content-Length"] = str(len(raw))
        self.headers.update(headers or {})
        import io

        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.response = None
        self.sent_headers: list[tuple[str, str]] = []
        self._method = method

    # BaseHTTPRequestHandler 的最小替身
    def send_response(self, code):
        self.response = (code, None)

    def send_header(self, key, value):
        self.sent_headers.append((key, value))

    def end_headers(self):
        pass

    def _send(self, code, body, content_type):
        self.response = (code, json.loads(body.decode()) if body[:1] == b"{" else body)

    def _json(self, data, code=200):
        self.response = (code, data)

    def _error(self, message, code=400):
        self.response = (code, {"ok": False, "error": message})

    def run(self):
        cls = type("H", (Fake, app.Handler), {})
        h = cls(self._method, self.path)
        h.headers = self.headers
        h.rfile = self.rfile
        h.wfile = self.wfile
        h.response = None
        h.sent_headers = []
        getattr(h, "do_" + self._method)()
        return h


def enable_auth(password="s3cret-pass", headers=None):
    h = Fake("POST", "/api/config", {"web": {"auth_enabled": True, "auth_password": password}},
             headers=headers).run()
    assert h.response[0] == 200


def test_login_page_is_served_without_auth(cfg):
    enable_auth()
    h = Fake("GET", "/login").run()
    assert h.response[0] == 200
    assert "登录面板" in h.response[1].decode("utf-8")


def test_root_redirects_to_login_instead_of_401(cfg):
    enable_auth()
    h = Fake("GET", "/").run()
    assert h.response[0] == 302
    assert ("Location", "/login") in h.sent_headers
    # 关键：不能再发 WWW-Authenticate，否则浏览器会弹原生对话框
    assert not any(k.lower() == "www-authenticate" for k, _ in h.sent_headers)


def test_login_sets_httponly_cookie_and_unlocks(cfg):
    enable_auth()
    h = Fake("POST", "/api/login", {"password": "s3cret-pass"}).run()
    assert h.response[0] == 200
    cookie = next(v for k, v in h.sent_headers if k.lower() == "set-cookie")
    assert app.SESSION_COOKIE in cookie
    assert "HttpOnly" in cookie
    assert f"Max-Age={app.SESSION_DAYS * 86400}" in cookie

    value = cookie.split(";")[0]
    ok = Fake("GET", "/api/state", headers={"Cookie": value}).run()
    assert ok.response[0] == 200


def test_wrong_password_is_rejected(cfg):
    enable_auth()
    h = Fake("POST", "/api/login", {"password": "nope"}).run()
    assert h.response[0] == 401
    assert "口令不正确" in h.response[1]["error"]


def test_forged_cookie_is_rejected(cfg):
    enable_auth()
    h = Fake("GET", "/api/state", headers={"Cookie": f"{app.SESSION_COOKIE}=forged"}).run()
    assert h.response[0] == 401


def test_cookie_dies_when_password_changes(cfg):
    enable_auth("first-pass")
    h = Fake("POST", "/api/login", {"password": "first-pass"}).run()
    cookie = next(v for k, v in h.sent_headers if k.lower() == "set-cookie").split(";")[0]
    assert Fake("GET", "/api/state", headers={"Cookie": cookie}).run().response[0] == 200

    enable_auth("second-pass", headers={"Cookie": cookie})
    assert Fake("GET", "/api/state", headers={"Cookie": cookie}).run().response[0] == 401


def test_logout_clears_the_cookie_and_invalidates_it(cfg):
    enable_auth()
    login = Fake("POST", "/api/login", {"password": "s3cret-pass"}).run()
    cookie = next(v for k, v in login.sent_headers if k.lower() == "set-cookie").split(";")[0]
    assert Fake("GET", "/api/state", headers={"Cookie": cookie}).run().response[0] == 200

    out = Fake("POST", "/api/logout", {}, headers={"Cookie": cookie}).run()
    assert out.response[0] == 200
    cleared = next(v for k, v in out.sent_headers if k.lower() == "set-cookie")
    assert "Max-Age=0" in cleared
    # 服务端也要作废旧 cookie，而不只是让浏览器丢掉它
    assert Fake("GET", "/api/state", headers={"Cookie": cookie}).run().response[0] == 401


def test_basic_auth_still_works_for_scripts(cfg):
    enable_auth()
    raw = base64.b64encode(b"gaze:s3cret-pass").decode()
    h = Fake("GET", "/api/state", headers={"Authorization": "Basic " + raw}).run()
    assert h.response[0] == 200


def test_ui_shows_the_fixed_username_and_logout():
    html = _panel_source()
    assert 'id="btnLogout"' in html
    login = (ROOT / "gaze" / "web" / "login.html").read_text(encoding="utf-8")
    assert "登录面板" in login
    assert ">gaze<" in login or "gaze</b>" in login
    # 登录页不出现口令输入以外的凭据字段
    assert 'type="password"' in login
