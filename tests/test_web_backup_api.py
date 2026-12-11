"""备份 API：状态、创建、预览、恢复与权限边界。"""
import base64
import io
import json
from email.message import Message
from pathlib import Path
from types import SimpleNamespace

import pytest

from gaze.store import Store, WatchEvent
from gaze.web import app

PREFIX = "/app/com-gaze"


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    from gaze.config import _ENV_OVERRIDES

    for name in (*_ENV_OVERRIDES, "GAZE_REQUIRE_PANEL_AUTH", "GAZE_PUBLISH_HOST"):
        monkeypatch.delenv(name, raising=False)
    data = tmp_path / "data"
    path = tmp_path / "config.toml"
    path.write_text('[general]\ntimezone = "UTC"\ndata_dir = "%s"\n' % data.as_posix(), encoding="utf-8")
    monkeypatch.setenv("GAZE_CONFIG_PATH", str(path))
    monkeypatch.setattr(app, "_panel_token", lambda: "test-only-panel-password")
    monkeypatch.setattr(app, "STATE", app.AppState())
    monkeypatch.setattr(app, "_RESTORE_LOCK", app.threading.Lock())
    data.mkdir(parents=True)
    store = Store(data / "digest.sqlite3")
    store.upsert_events([WatchEvent(
        bvid="BV1backup0001", aid=1, title="备份演示", up_name="UP", up_mid=1,
        cover_url="", duration=600, video_time=600, view_at=1_700_000_000,
        local_date="2026-12-01", progress=600,
    )])
    store.close()
    yield path
    monkeypatch.setattr(app, "STATE", app.AppState())


class Fake:
    def __init__(self, method, path, body=None, headers=None):
        self.method = method
        self.path = path
        self.headers = Message()
        if not path.startswith(PREFIX):
            self.headers["Authorization"] = "Basic " + base64.b64encode(b"gaze:test-only-panel-password").decode()
        for key, value in (headers or {}).items():
            self.headers[key] = value
        raw = b""
        if isinstance(body, (bytes, bytearray)):
            raw = bytes(body)
        elif body is not None:
            raw = json.dumps(body).encode()
            self.headers["Content-Type"] = "application/json"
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

    def run(self, gateway=None):
        cls = type("H", (Fake, app.Handler), {})
        h = cls(self.method, self.path, None)
        h.headers = self.headers
        h.rfile = self.rfile
        h.wfile = self.wfile
        h.response = None
        h.sent = []
        if gateway is not None:
            h.server = SimpleNamespace(gateway_mode=gateway)
        getattr(h, "do_" + self.method)()
        return h


ADMIN = {"X-Trim-Userid": "1000", "X-Trim-Isadmin": "true", "X-Trim-Username": "admin"}
READER = {"X-Trim-Userid": "1001", "X-Trim-Isadmin": "false", "X-Trim-Username": "reader"}


def _create(body, gateway=False, headers=None):
    path = (PREFIX if gateway else "") + "/api/backup/create"
    return Fake("POST", path, body, headers).run(gateway=gateway)


def _preview(blob, password="", gateway=False, headers=None):
    path = (PREFIX if gateway else "") + "/api/backup/preview"
    return Fake("POST", path, blob, {
        **(headers or {}),
        "Content-Type": "application/octet-stream",
        "X-Gaze-Backup-Password": password,
    }).run(gateway=gateway)


def _restore(body, gateway=False, headers=None):
    path = (PREFIX if gateway else "") + "/api/backup/restore"
    return Fake("POST", path, body, headers).run(gateway=gateway)


def test_status_reports_allowed_scopes(cfg):
    h = Fake("GET", "/api/backup/status").run()
    payload = h.response[1]
    assert h.response[0] == 200 and payload["allowed"] is True
    assert payload["scopes"] == ["data", "settings", "all"]
    assert payload["max_archive_bytes"] == app._backup_module().MAX_ARCHIVE_BYTES


def test_create_data_backup_downloads_a_zip(cfg):
    h = _create({"scope": "data", "credentials": False, "password": ""})
    assert h.response[0] == 200
    headers = dict(h.sent)
    assert headers["Content-Type"] == "application/zip"
    assert headers["Content-Disposition"].startswith('attachment; filename="gaze-backup-data-')
    assert headers["Content-Disposition"].endswith('.zip"')
    assert h.wfile.getvalue()[:2] == b"PK"


def test_backup_then_preview_then_restore_round_trip(cfg):
    blob = _create({"scope": "all", "credentials": False}).wfile.getvalue()

    previewed = _preview(blob)
    assert previewed.response[0] == 200
    payload = previewed.response[1]
    assert payload["manifest"]["scope"] == "all"
    assert set(payload["restorable_parts"]) == {"database", "cache", "exports", "settings"}

    restored = _restore({"token": payload["token"], "parts": ["data", "settings"]})
    assert restored.response[0] == 200
    result = restored.response[1]
    assert result["ok"] is True
    assert "database" in result["restored"]


def test_restore_token_is_single_use(cfg):
    blob = _create({"scope": "data"}).wfile.getvalue()
    token = _preview(blob).response[1]["token"]
    assert _restore({"token": token, "parts": ["data"]}).response[0] == 200
    assert _restore({"token": token, "parts": ["data"]}).response[0] == 400


def test_expired_or_unknown_token_is_rejected(cfg):
    assert _restore({"token": "nope", "parts": ["data"]}).response[0] == 400


def test_preview_rejects_garbage_and_empty_bodies(cfg):
    assert _preview(b"not-a-zip").response[0] == 400
    assert _preview(b"").response[0] == 400


def test_restore_is_blocked_while_a_job_runs(cfg):
    blob = _create({"scope": "data"}).wfile.getvalue()
    token = _preview(blob).response[1]["token"]
    app.STATE.running = True
    try:
        assert _restore({"token": token, "parts": ["data"]}).response[0] == 409
    finally:
        app.STATE.running = False


def test_create_and_run_are_blocked_during_restore(cfg):
    assert app._RESTORE_LOCK.acquire(blocking=False)
    try:
        assert _create({"scope": "data"}).response[0] == 409
        assert Fake("POST", "/api/run", {"date": "2026-12-01"}).run().response[0] == 409
    finally:
        app._RESTORE_LOCK.release()


def test_credentials_need_admin_in_gateway_mode(cfg):
    h = _create({"scope": "data", "credentials": True, "password": "backup-pass"}, gateway=True, headers=READER)
    assert h.response[0] == 403


def test_reader_cannot_create_settings_backup(cfg):
    assert _create({"scope": "settings"}, gateway=True, headers=READER).response[0] == 403


def test_reader_can_restore_data_part_only(cfg):
    (Path(cfg).parent / "gateway-users").write_text("reader\n", encoding="utf-8")
    admin_blob = _create({"scope": "all"}, gateway=True, headers=ADMIN).wfile.getvalue()
    previewed = _preview(admin_blob, gateway=True, headers=READER)
    assert previewed.response[0] == 200
    payload = previewed.response[1]
    assert payload["restorable_parts"] == ["database", "cache", "exports"]

    assert _restore({"token": payload["token"], "parts": ["settings"]},
                    gateway=True, headers=READER).response[0] == 403
    for unsafe in ({}, {"parts": []}, {"parts": ["all"]}):
        assert _restore({"token": payload["token"], **unsafe}, gateway=True, headers=READER).response[0] == 400
    ok = _restore({"token": payload["token"], "parts": ["database"]},
                  gateway=True, headers=READER)
    assert ok.response[0] == 200
    assert ok.response[1]["restored"] == ["database"]


def test_restore_requires_json_content_type(cfg):
    h = Fake("POST", "/api/backup/restore", b"{}", {"Content-Type": "text/plain"})
    assert h.run().response[0] == 415


def test_encrypted_backup_needs_the_password(cfg):
    blob = _create({"scope": "all", "credentials": False, "password": "backup-pass"}).wfile.getvalue()
    assert _preview(blob).response[0] == 400
    assert _preview(blob, password="wrong-pass").response[0] == 400
    assert _preview(blob, password="backup-pass").response[0] == 200

def test_tcp_without_panel_password_cannot_back_up(cfg, monkeypatch):
    monkeypatch.setattr(app, "_panel_token", lambda: "")
    status = Fake("GET", "/api/backup/status").run()
    assert status.response[0] == 200 and status.response[1]["allowed"] is False
    assert _create({"scope": "data"}).response[0] == 403
