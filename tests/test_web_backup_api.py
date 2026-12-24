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


def test_gateway_transcript_segments_and_plain_text(cfg):
    for segments in ([], [{'start': 61, 'end': 62, 'text': '原文'}]):
        with Store(app._load_cfg().db_path) as store:
            store.save_transcript('BV1backup0001', source='ai', language='ai-zh',
                                  text='原文', segments=segments, notes='track=ai-zh')
        status, body = Fake('GET', PREFIX + '/api/transcript?bvid=BV1backup0001',
                            headers=ADMIN).run(gateway=True).response
        assert status == 200 and body['bvid'] == 'BV1backup0001'
        assert body['segments'] == segments and body['text'] == ('' if segments else '原文')
        assert body['language'] == 'ai-zh' and body['chars'] == 2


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
    assert payload["scopes"] == ["data", "settings", "all", "database", "compact"]
    assert payload['max_expanded_bytes'] == 256 * 1024**2
    assert payload['sizes'] == {'database': app._load_cfg().db_path.stat().st_size, 'cache': 0, 'exports': 0}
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
    assert status.response[1]['sizes'] is None
    assert _create({"scope": "data"}).response[0] == 403


def test_compact_backup_ignores_large_cache_and_restores_only_selected_parts(cfg, monkeypatch):
    settings = app._load_cfg()
    cache = settings.data_dir / 'cache' / 'nested' / 'large'
    cache.parent.mkdir(parents=True, exist_ok=True)
    with cache.open('wb') as f:
        f.truncate(1024**2)
    report = settings.data_dir / 'exports' / 'daily.md'
    report.parent.mkdir(exist_ok=True)
    report.write_bytes(b'old')
    monkeypatch.setattr(app._backup_module(), 'MAX_EXPANDED_BYTES', 1024**2)
    status = Fake('GET', '/api/backup/status').run().response[1]
    assert status['sizes']['cache'] == 1024**2 and status['sizes']['exports'] == 3
    assert _create({'scope':'all'}).response[0] == 400
    blob = _create({'scope':'compact', 'password':'temporary', 'credentials':True}).wfile.getvalue()
    preview = _preview(blob, 'temporary').response[1]
    assert preview['manifest']['scope'] == 'compact'
    assert preview['restorable_parts'] == ['database','settings']
    report.write_bytes(b'new')
    result = _restore({'token':preview['token'], 'parts':['database','settings']})
    assert result.response[0] == 200
    assert report.read_bytes() == b'new' and cache.stat().st_size == 1024**2
    with Store(settings.db_path) as store:
        assert len(store.events_for_date('2026-12-01')) == 1


def test_database_only_reader_permissions_and_wal(cfg):
    (cfg.parent / 'gateway-users').write_text('reader\n', encoding='utf-8')
    settings = app._load_cfg()
    with Store(settings.db_path) as store:
        store.set_meta('test_size', 'x' * 100000)
        status = Fake('GET', PREFIX+'/api/backup/status', headers=READER).run(gateway=True).response[1]
        assert status['scopes'] == ['data', 'database']
        assert _create({'scope':'compact'}, True, READER).response[0] == 403
        blob = _create({'scope':'database'}, True, READER).wfile.getvalue()
        manifest = _preview(blob, gateway=True, headers=READER).response[1]['manifest']
        assert manifest['scope'] == 'database' and manifest['parts'] == ['database']
        assert manifest['database']['size'] == status['sizes']['database']


def test_storage_inventory_and_targeted_cleanup(cfg):
    settings = app._load_cfg()
    cache = settings.cache_dir
    bvid = 'BV' + 'a' * 10
    files = [cache/'snapshots'/'snapshots'/f'{bvid}-p1-s0-123456789abc.jpg',
             cache/'frames'/bvid/'preview-17.jpg', cache/'frames'/bvid/f'{bvid}_01.jpg',
             cache/'covers'/('thumb-' + 'b'*32 + '.img'), cache/'frames'/bvid/'personal.jpg',
             settings.export_dir/'report.html']
    for file in files:
        file.parent.mkdir(exist_ok=True, parents=True)
        file.write_bytes(b'test')
    status = Fake('GET', '/api/storage').run().response[1]
    assert status['can_clear'] and status['sizes']['cache'] == 20
    assert status['sizes']['cleanable'] == {'snapshots':4, 'frames':8, 'covers':4}
    route = '/api/storage/clear'
    for kinds in ([], ['../exports'], ['frames','database'], ['cache'], 'frames'):
        assert Fake('POST', route, {'kinds':kinds}).run().response[0] == 400
    body = {'kinds':['snapshots','frames']}
    app.STATE.running = True
    assert Fake('POST', route, body).run().response[0] == 409
    app.STATE.running = False
    (cfg.parent / 'gateway-users').write_text('reader\n', encoding='utf-8')
    assert Fake('POST', PREFIX+route, body, READER).run(gateway=True).response[0] == 403
    assert all(p.exists() for p in files)
    assert Fake('POST', route, body).run().response[0] == 409  # old UI must not bypass preview
    assert all(p.exists() for p in files)
    preview = Fake('POST', '/api/storage/plan', body).run().response[1]
    assert preview['summary']['count'] == 3 and preview['summary']['bytes'] == 12
    done = Fake('POST', '/api/storage/execute', {'token':preview['token']}).run()
    assert done.response == (200, {'ok':True,'removed':3,'bytes':12,'failed':0,'skipped':0})
    assert not any(p.exists() for p in files[:3]) and all(p.exists() for p in files[3:])
    with Store(settings.db_path) as store:
        assert len(store.events_for_date('2026-12-01')) == 1
    assert Fake('GET', '/api/storage').run().response[1]['sizes']['cache'] == 8


def test_report_retention_boundaries_and_unrelated_files(cfg):
    from datetime import date
    from gaze.render.retention import prune_reports
    settings = app._load_cfg()
    root = settings.export_dir
    root.mkdir(exist_ok=True)
    settings.render.filename = 'report.{date}'
    assert settings.render.retention_days == 30
    for day in ['2026-01-01', '2026-01-02', '2026-01-31', '2026-02-31']:
        (root / f'{day}-bilibili-daily.html').write_text(f'<title>B站观看日报 · {day}</title>', encoding='utf8')
        (root / f'report.{day}.md').write_text(f'# B站观看日报 · {day}\n\n> test', encoding='utf8')
    (root / 'report.2025-01-01.md').write_bytes(b'personal notes')
    assert prune_reports(settings, today=date(2026, 1, 31))['removed'] == 2
    assert not list(root.glob('*2026-01-01*')) and len(list(root.iterdir())) == 7
    settings.render.retention_days = 0
    assert prune_reports(settings, today=date(2027, 1, 1))['removed'] == 0


def test_report_retention_saved_and_history_rendered_without_export(cfg):
    route = '/api/storage/retention'
    assert Fake('GET','/api/storage').run().response[1]['retention_days'] == 30
    settings = app._load_cfg()
    day = '2026-12-01'
    old = '2001-01-01'
    with Store(settings.db_path) as store:
        store.save_daily_digest(day, {'overview_md':'cached-overview'})
        store.save_daily_digest(old, {'overview_md':'archived-overview'})
    settings.export_dir.mkdir(exist_ok=True)
    file = settings.export_dir / f'{old}-bilibili-daily.html'
    file.write_text(f'<title>B站观看日报 · {old}</title>', encoding='utf8')
    for value in [-1, True, 36501, 1.25, '7']:
        assert Fake('POST',route,{'days':value}).run().response[0] == 400
    (cfg.parent / 'gateway-users').write_text('reader\n',encoding='utf8')
    assert Fake('POST',PREFIX+route,{'days':7},READER).run(gateway=True).response[0] == 403
    assert Fake('POST',route,{'days':0}).run().response[0] == 200 and file.exists()
    assert Fake('POST',route,{'days':7}).run().response[1]['removed'] == 1
    assert app._load_cfg().render.retention_days == 7 and not file.exists()
    for target, marker in [(day,b'cached-overview'),(old,b'archived-overview')]:
        response = Fake('GET','/api/report?date='+target).run()
        assert response.response[0] == 200 and marker in response.wfile.getvalue()
    assert not file.exists()
    assert Fake('GET','/api/report?date=1999-11-01').run().response[0] == 404
    saved = _create({'scope':'settings'}).wfile.getvalue()
    token = _preview(saved).response[1]['token']
    Fake('POST',route,{'days':0}).run()
    assert _restore({'token':token,'parts':['settings']}).response[0] == 200
    assert app._load_cfg().render.retention_days == 7
