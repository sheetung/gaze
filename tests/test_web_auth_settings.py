"""设置页的安全开���：默认关闭，开启后需要口令登录。

锁定四件事：
1. 默认不要求口令；
2. 开启口令必须提供 >=6 位、写入的是加盐哈希而不是明文；
3. 开启后 GET/POST 都要认证，错误口令 401；
4. 关闭口令后恢复免登录，配置文件里的哈希被清掉。
"""

import base64
import json
import pathlib

import pytest

from gaze import web as webpkg  # noqa: F401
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


class Handler:
    def __init__(self, method: str, path: str, body: dict | None = None, headers: dict | None = None):
        self.method = method
        self.path = path
        self.headers = {"Host": "panel.local"}
        if body is not None:
            raw = json.dumps(body).encode()
            self.headers["Content-Type"] = "application/json"
            self.headers["Content-Length"] = str(len(raw))
        else:
            raw = b""
        self.headers.update(headers or {})
        import io

        self.rfile = io.BytesIO(raw)
        self.wfile = io.BytesIO()
        self.response = None

    def _send(self, code, body, content_type):
        self.response = (code, json.loads(body.decode("utf-8")) if body[:1] in b"{" else body)

    def _json(self, data, code=200):
        self.response = (code, data)

    def _error(self, message, code=400):
        self.response = (code, {"ok": False, "error": message})


def _handler_cls():
    cls = type("H", (Handler, app.Handler), {})
    return cls


def _post(path, body, headers=None):
    h = _handler_cls()("POST", path, body, headers)
    h.do_POST()
    return h.response


def _get(path, headers=None):
    h = _handler_cls()("GET", path, None, headers)
    h.do_GET()
    return h.response


def _basic(password: str) -> dict:
    raw = base64.b64encode(f"gaze:{password}".encode()).decode()
    return {"Authorization": "Basic " + raw}


def test_auth_is_off_by_default(cfg):
    code, payload = _get("/api/state")
    assert code == 200
    web = payload["config"]["web"]
    assert web["auth_enabled"] is False
    assert web["auth_from_env"] is False


def test_enabling_auth_requires_a_long_enough_password(cfg):
    code, payload = _post("/api/config", {"web": {"auth_enabled": True, "auth_password": "123"}})
    assert code == 400
    assert "至少 10 位" in payload["error"]
    # 9 位仍然太短（边界值），10 位才允许
    assert _post("/api/config", {"web": {"auth_enabled": True, "auth_password": "123456789"}})[0] == 400
    assert _post("/api/config", {"web": {"auth_enabled": True, "auth_password": "1234567890"}})[0] == 200


def test_enabling_auth_stores_a_salted_hash_not_the_password(cfg):
    code, _ = _post("/api/config", {"web": {"auth_enabled": True, "auth_password": "s3cret-pass"}})
    assert code == 200
    text = cfg.read_text(encoding="utf-8")
    assert "s3cret-pass" not in text
    assert "auth_hash" in text and "auth_salt" in text
    assert app._config_password_enabled() is True
    assert app._panel_auth_required() is True


def test_auth_gates_get_and_post_then_accepts_the_password(cfg):
    _post("/api/config", {"web": {"auth_enabled": True, "auth_password": "s3cret-pass"}})

    assert _get("/api/state")[0] == 401
    assert _post("/api/run", {"date": "2026-12-07"})[0] == 401
    assert _get("/healthz")[0] == 200          # 健康检查保持公开
    assert _get("/api/state", _basic("wrong"))[0] == 401
    assert _get("/api/state", _basic("s3cret-pass"))[0] == 200


def test_disabling_auth_clears_the_hash(cfg):
    _post("/api/config", {"web": {"auth_enabled": True, "auth_password": "s3cret-pass"}})
    code, _ = _post("/api/config", {"web": {"auth_enabled": False}}, _basic("s3cret-pass"))
    assert code == 200
    text = cfg.read_text(encoding="utf-8")
    assert "auth_hash" not in text
    assert app._panel_auth_required() is False
    assert _get("/api/state")[0] == 200


def test_environment_token_takes_precedence(cfg, monkeypatch):
    monkeypatch.setenv(PANEL_TOKEN_ENV, "env-pass")
    code, payload = _get("/api/state", _basic("env-pass"))
    assert code == 200
    assert payload["config"]["web"]["auth_from_env"] is True
    # 环境变量接管时，界面不允许改
    assert _post("/api/config", {"web": {"auth_enabled": False}}, _basic("env-pass"))[0] == 400


def test_ui_exposes_the_security_tab():
    html = _panel_source()
    assert 'data-stab="security"' in html
    assert 'id="authEnabled"' in html
    assert 'id="authPassword"' in html
    # 口令不回显到页面
    assert "auth_hash" not in html and "auth_salt" not in html
