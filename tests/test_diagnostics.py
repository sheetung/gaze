"""Offline tests of task history, privacy, retention and the panel endpoints."""
import io
import sqlite3
from types import SimpleNamespace

import pytest

from gaze import service
from gaze.config import _ENV_OVERRIDES, load_config
from gaze.progress import ProgressEvent
from gaze.web import app, diagnostics


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    for name in (*_ENV_OVERRIDES, 'GAZE_REQUIRE_PANEL_AUTH', 'GAZE_' + 'PANEL_TOKEN'):
        monkeypatch.delenv(name, raising=False)
    cfg = load_config(overrides={
        'general': {'data_dir': str(tmp_path), 'timezone': 'UTC'},
        'bilibili': {'sessdata': 'synthetic-login'},
        'llm': {'api_key': 'synthetic-key', 'item_model': 'example/model-1',
                'vision_model': 'https://private.example/key', 'digest_model': 'synthetic-key'},
        'webhook': {'url': 'https://private.example/path', 'secret': 'synthetic-hook'},
    })
    monkeypatch.setattr(app, 'STATE', app.AppState())
    monkeypatch.setattr(app, '_load_cfg', lambda: cfg)
    return cfg


class Request(app.Handler):
    def __init__(self, path):
        self.path = path
        self.headers = {'Content-Type': 'application/json', 'Content-Length': '2'}
        self.rfile = io.BytesIO(b'{}')

    def _json(self, data, code=200):
        self.response = code, data


def request(path, post=False):
    req = Request('/api/logs' + path)
    (req.do_POST if post else req.do_GET)()
    return req.response


def test_privacy_history_clear_and_filters(cfg, monkeypatch):
    state = app.STATE
    assert request('')[1]['runs'] == []
    assert state.begin(cfg, ['2025-10-01'], True)
    first = state.run_id
    state.log(ProgressEvent('私有标题 synthetic-key synthetic-login synthetic-hook', safe='开始处理视频',
                            stage='单条', item='1/4'))
    state.log('不可信正文 /private/location https://private.example/?token=abcd')
    state.note('模型请求失败（HTTP 502）', 'ERROR', '模型')
    state.note('网络异常 ReadTimeout', 'WARN', '模型')
    assert request('/clear', True)[0] == 409
    state.finish('failed')
    page = request('?run=latest')[1]
    assert page['run']['status'] == 'failed'
    local = str(page['entries'])
    assert '私有标题' in local and 'synthetic-' not in local and 'private.example' not in local
    errors = request('?level=ERROR')[1]
    assert len(errors['entries']) == errors['counts']['ERROR'] == 2
    assert errors['counts']['WARN'] == 1
    assert all(e['level'] == 'ERROR' for e in errors['entries'])
    assert state.begin(cfg, ['2025-10-02'], False, 'scheduled')
    state.request_cancel()
    state.finish('cancelled')
    monkeypatch.setattr(app, 'STATE', app.AppState())
    latest = request('')[1]
    assert latest['run']['source'] == 'scheduled' and latest['run']['status'] == 'cancelled'
    assert len(latest['runs']) == 2
    text = request('/export?run=' + str(first))[1]['text']
    assert 'HTTP 502  1 条' in text and 'ReadTimeout  1 条' in text
    assert '[1/4] [单条] 开始处理视频' in text and 'example/model-1' in text
    assert not any(w in text for w in ('私有标题','synthetic-', 'private', '不可信正文', 'https://'))
    for path in ('?level=foo', '?run=-1', '?before=0', '/export?run=abc', '?run=9223372036854775808'):
        assert request(path)[0] == 400
    assert request('/clear', True)[0] == 200
    assert request('')[1]['runs'] == []
    assert request('/export?run=' + str(first))[0] == 404


def test_interruption_expiry_paging_and_size(cfg, monkeypatch):
    state = app.STATE
    monkeypatch.setattr(diagnostics, 'PAGE', 5)
    assert state.begin(cfg, ['2025-01-01'], False)
    for i in range(12):
        state.note(f'步骤 {i}')
    db = diagnostics.Journal(cfg.data_dir)
    page = db.page()
    assert page['run']['status'] == 'interrupted' and page['has_more']
    previous = db.page(before=str(page['entries'][0]['id']))
    assert previous['entries'][-1]['id'] + 1 == page['entries'][0]['id']
    assert '步骤 0\n' in db.export(str(state.run_id))
    with db.connection() as conn:
        conn.execute('UPDATE runs SET ended=0')
    assert not db.page()['runs']
    monkeypatch.setattr(diagnostics, 'MAX_BYTES', 128 * 1024)
    run = db.start(cfg, ['2025-10-01'], 'manual', '')
    for i in range(120):
        db.append(run, 'WARN', 'x'*720, str(i)+'y'*720)
    assert db.path.stat().st_size <= diagnostics.MAX_BYTES
    assert db.page()['warning'] and db.page()['entries']
    assert '119yyyy' in db.export(str(run))


def test_offline_job_summary_and_failures(cfg, monkeypatch):
    class FakeService:
        def __init__(self, config, progress):
            self.store = SimpleNamespace(close=lambda: None, get_daily_digest=lambda date: {})

        async def process_day(self, date, *, force):
            return service.RunSummary(date, watched=4, processed=2, degraded=1, skipped=1,
                                      failed=[dict(title='私有标题', reason='private-body')])

        async def build_report(self, date, *, force):
            raise PermissionError('/private/path')

    monkeypatch.setattr(service, 'DigestService', FakeService)
    dates = ['2025-01-01', '2025-01-02']
    assert app.STATE.begin(cfg, dates, False)
    run = app.STATE.run_id
    app._run_job(dates, False, True, False, False)
    result = request('/export?run=' + str(run))[1]['text']
    assert '观看记录  8' in result and '总结成功  2' in result and '降级  2' in result
    assert 'PermissionError' in result and '部分失败' in result
    assert 'private' not in result + str(app.STATE.snapshot())
    assert '私有标题' not in result


def test_storage_error_does_not_stop_job(cfg, monkeypatch):
    def fail(*args):
        raise sqlite3.OperationalError('private')
    monkeypatch.setattr(diagnostics.Journal, 'append', fail)
    assert app.STATE.begin(cfg, ['2025-10-01'], False)
    app.STATE.finish('success')
    assert not app.STATE.running and app.STATE.logs
    assert request('')[1]['warning']
