"""Offline end-to-end checks for 0.13 operations, including real loopback HTTP."""
from __future__ import annotations

import hashlib
import io
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from gaze import backup, backup_stream
from gaze.web import app, storage_jobs as jobs
from test_web_backup_api import ADMIN, READER, PREFIX, Fake, cfg

OCTETS = {'Content-Type': 'application/octet-stream'}


@pytest.fixture(autouse=True)
def private_tickets(monkeypatch):
    monkeypatch.setattr(jobs, '_tickets', {})
    monkeypatch.setattr(app, '_RECOVERY_REQUIRED', False)
    yield
    for key in list(jobs._tickets):
        jobs.discard(key)


def post(path, body, headers=None):
    return Fake('POST', '/api/'+path, body, headers).run().response


def test_preview_clean_changed_file_and_admin(cfg):
    data = app._load_cfg().data_dir
    root = data / 'cache' / 'covers'
    root.mkdir(parents=True, exist_ok=True)
    f, g, h = [root / ('thumb-' + c * 32 + '.img') for c in 'abc']
    f.write_bytes(b'a'); g.write_bytes(b'four'); (root/'unrelated').write_bytes(b'private')
    args = {'kinds':['covers']}
    (cfg.parent/'gateway-users').write_text('reader\n')
    assert Fake('POST', PREFIX+'/api/storage/plan',args, READER).run(True).response[0] == 403
    for invalid in (['database'], ['rollback'], ['../cache'], ['models'], ['temporary','settings'], []):
        assert post('storage/plan', {'kinds':invalid})[0] == 400
    code, plan = post('storage/plan', args)
    assert code == 200 and plan['summary'] == dict(count=2,bytes=5,kinds=['covers'])
    assert f.exists() and g.exists() and 'private' not in str(plan)
    g.write_bytes(b'changed'); h.write_bytes(b'new')
    token = {'token':plan['token']}
    assert Fake('POST',PREFIX+'/api/storage/execute',token,ADMIN).run(True).response[0] == 400
    assert post('backup/restore',token | {'parts':['data']})[0] == 400
    assert post('storage/execute',token) == (200,dict(ok=True,removed=1,bytes=1,skipped=1,failed=0))
    assert post('storage/execute',token)[0] == 400
    assert not f.exists() and g.exists() and h.exists() and (root/'unrelated').exists()
    inventory = Fake('GET','/api/storage').run().response[1]['inventory']
    assert {'database','settings','covers','frames','snapshots','logs','migrations','rollback','models','dependencies','exports','temporary','other'} <= {r['key'] for r in inventory['categories']}
    assert all(not r['cleanable'] for r in inventory['categories'] if r['key'] not in {'covers','frames','snapshots','temporary'})


def test_new_download_authorization_expiry_and_no_settings_leak(cfg,monkeypatch):
    body = dict(scope='compact', credentials=False, password='传输口令')
    code, prepared = post('backup/prepare',body)
    assert code == 200 and '传输口令' not in str(prepared)
    token = prepared['token']
    url = '/api/backup/download?token='+token
    work = app._load_cfg().data_dir / jobs.WORK
    assert Fake('GET',PREFIX+url,headers=ADMIN).run(True).response[0] == 400
    assert any(work.iterdir())
    download = Fake('GET',url).run()
    assert download.response[0] == 200 and download.wfile.getvalue().startswith(b'GAZEBK02')
    assert not any(work.iterdir()) and Fake('GET',url).run().response[0] == 400
    assert post('backup/preview',download.wfile.getvalue(),OCTETS)[0] == 400
    assert not any(work.iterdir())
    token = post('backup/prepare',body)[1]['token']
    jobs._tickets[token].expires = 0
    assert Fake('GET','/api/backup/download?token='+token).run().response[0] == 400
    assert not any(work.iterdir())
    monkeypatch.setattr(app, '_panel_token', lambda:'')
    assert post('backup/prepare',body)[0] == 403
    assert post('storage/plan',{'kinds':['frames']})[0] == 403
    assert Fake('GET','/api/backup/progress?id=any').run().response[0] == 403


def test_upload_abort_low_disk_and_recovery_work(cfg,monkeypatch):
    data = app._load_cfg().data_dir
    active = jobs.Workspace(data)
    stale = jobs.Workspace(data)
    stale.lease.close()
    foreign = active.path.parent / ('job-'+'a'*32)
    foreign.mkdir(mode=0o700)
    jobs.cleanup_stale(data)
    assert foreign.exists() and active.path.exists() and not stale.path.exists()
    active.close()
    bad=Fake('POST','/api/backup/preview',b'abcd',OCTETS)
    bad.rfile=io.BytesIO(b'abc')
    assert bad.run().response[0] == 400
    monkeypatch.setattr(jobs.shutil,'disk_usage',lambda _: SimpleNamespace(free=1))
    code, res=post('backup/preview', b'abcd', OCTETS)
    assert code == 400 and '空间不足' in res['error']
    assert list(foreign.parent.iterdir()) == [foreign]


@pytest.mark.parametrize('fmt', ['md', 'html'])
def test_report_download_returns_file_or_renders_locally(cfg, fmt):
    url='/api/report?date=2026-12-01&download='+fmt
    res=Fake('GET',url).run()
    assert res.response[0]==200 and '备份演示' in res.wfile.getvalue().decode()
    assert dict(res.sent)['Content-Disposition']==f'attachment; filename="gaze-2026-12-01.{fmt}"'
    settings=app._load_cfg()
    dest=settings.export_dir/(settings.render.filename.format(date='2026-12-01')+'.'+fmt)
    assert not dest.exists()
    dest.parent.mkdir(exist_ok=True)
    dest.write_bytes(b'not a report')
    assert Fake('GET',url).run().wfile.getvalue()!=dest.read_bytes()
    title='B站观看日报 · 2026-12-01'
    dest.write_text(f'# {title}\n\n> saved' if fmt=='md' else f'<title>{title}</title>saved',encoding='utf8')
    assert Fake('GET',url).run().wfile.getvalue()==dest.read_bytes()
    assert Fake('GET',url.replace('2026-12-01','2000-01-01')).run().response[0]==404
    assert Fake('GET',url+'x').run().response[0]==400


@pytest.mark.parametrize('fmt',['md','html'])
def test_report_range_archive(cfg,fmt):
    import zipfile
    settings=app._load_cfg()
    settings.export_dir.mkdir(exist_ok=True)
    for day in ['2000-11-30','2000-12-02','2000-12-03']:
        title=f'B站观看日报 · {day}'
        path=settings.export_dir/(settings.render.filename.format(date=day)+'.'+fmt)
        path.write_bytes((f'# {title}\n\n> example' if fmt=='md' else f'<title>{title}</title>').encode())
    body={'from':'2000-12-03','to':'2000-11-30','format':fmt}
    code,resp=post('report/prepare',body)
    assert code==200 and resp['count']==2 and resp['missing']==['2000-12-01']
    url='/api/report/download?token='+resp['token']
    assert Fake('GET',PREFIX+url,headers=ADMIN).run(True).response[0]==400
    result=Fake('GET',url).run()
    with zipfile.ZipFile(io.BytesIO(result.wfile.getvalue())) as archive:
        assert archive.namelist()==['gaze-2000-11-30.'+fmt,'gaze-2000-12-02.'+fmt,'未导出日期.txt']
        assert archive.read('未导出日期.txt')==b'2000-12-01'
    assert Fake('GET',url).run().response[0]==400
    assert post('report/prepare',body|{'to':'2000-01-01'})[0]==400
    assert post('report/prepare',body|{'from':'2000-12-01','to':'2000-12-02'})[0]==404
    assert not any((settings.data_dir/jobs.WORK).iterdir())


def test_every_day_settings_roundtrip(cfg):
    assert post('config',{'schedule':{'days':[]}})[0] == 200
    code, result = post('backup/prepare', {'scope':'compact'})
    assert code == 200, result
    data = Fake('GET', '/api/backup/download?token='+result['token']).run().wfile.getvalue()
    assert post('config',{'schedule':{'days':['fri']}})[0] == 200
    token = post('backup/preview',data,OCTETS)[1]['token']
    assert post('backup/restore',{'token':token,'parts':['settings']})[0]==200
    assert not app._load_cfg().schedule.days and app._read_raw_config()['schedule']['days']==[]


def test_other_process_maintenance_and_pending_recovery(cfg, monkeypatch):
    from gaze.storage.restore_guard import storage_session
    settings = app._load_cfg()
    with storage_session(settings.data_dir):
        code, response = post('backup/prepare', {'scope':'database'})
        assert code == 400 and '另一个进程' in response['error']
    response = post('backup/prepare', {'scope':'database'})[1]
    blob = Fake('GET', '/api/backup/download?token='+response['token']).run().wfile.getvalue()
    preview = post('backup/preview', blob, OCTETS)[1]
    def uncertain(*args, **kw):
        (settings.data_dir/'.gaze-restore.pending').touch()
        raise backup.BackupError('恢复状态不确定')
    monkeypatch.setattr(backup, 'restore', uncertain)
    assert post('backup/restore',dict(token=preview['token'],parts=['database']))[0]==400
    assert Fake('GET','/api/state').run().response[0]==503
    assert app._scheduled_runner(None,'schedule')['status']=='skipped'


def test_maintenance_progress_and_schedule(cfg,monkeypatch):
    op='a'*32
    def create(*args,progress,**kw):
        progress('archive',10,100)
        assert Fake('GET','/healthz').run().response[0]==200
        assert Fake('GET','/api/backup/progress?id='+op).run().response[1]['done']==10
        assert Fake('GET',PREFIX+'/api/backup/progress?id='+op,headers=ADMIN).run(True).response[1]['done']==0
        assert app._scheduled_runner(None,'schedule')['status']=='skipped'
        assert Fake('GET','/api/state').run().response[0]==409
        assert post('storage/plan',{'kinds':['covers']})[0]==409
        raise backup.BackupError('预检中止')
    monkeypatch.setattr(backup_stream,'create_file',create)
    code,res=post('backup/prepare',dict(scope='compact'),{'X-Gaze-Operation':op})
    assert code==400 and res['error']=='预检中止'
    assert not jobs._progress and not app._RESTORE_LOCK.locked()
    assert not any((app._load_cfg().data_dir/jobs.WORK).iterdir())


def test_round_trip_http_over_legacy_limits(cfg,monkeypatch,tmp_path):
    """Use a real 257 MiB file, not a small fixture with patched limits."""
    if jobs.shutil.disk_usage(tmp_path).free < 2*1024**3:
        pytest.skip('large transfer fixture requires 2 GiB free')
    data=app._load_cfg().data_dir
    cache=data/'cache';cache.mkdir(exist_ok=True)
    file=cache/'opaque.img'
    block=os.urandom(1024*1024)
    with file.open('wb') as out:
        for _ in range(257):out.write(block)
    with file.open('rb') as f: expected=hashlib.file_digest(f,'sha256').digest()
    def no_legacy(*args,**kw):pytest.fail('in-memory transfer')
    monkeypatch.setattr(backup,'create',no_legacy)
    monkeypatch.setattr(backup,'inspect',no_legacy)
    with app.ThreadingHTTPServer(('127.0.0.1',0),app.Handler) as server:
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        try:
            with httpx.Client(base_url=f'http://127.0.0.1:{server.server_port}/api/backup/',
                              auth=('gaze','test-only-panel-password'),trust_env=False,timeout=120) as client:
                assert client.get('status').json()['streaming']
                body=dict(scope='data',password='offline-test')
                output=tmp_path/'large.gazebak'
                result=client.post('prepare',json=body).raise_for_status().json()
                assert result['size'] > 128*1024**2
                with client.stream('GET','download',params={'token':result['token']}) as response,output.open('wb') as out:
                    response.raise_for_status()
                    for chunk in response.iter_bytes(1024*1024):out.write(chunk)
                assert output.stat().st_size==result['size']
                file.write_bytes(b'current')
                with output.open('rb') as src:
                    preview=client.post('preview',content=src,headers=OCTETS | {'X-Gaze-Backup-Password':body['password']}).raise_for_status().json()
                assert preview['manifest']['total_bytes'] > 256*1024**2 and file.read_bytes()==b'current'
                assert client.post('restore',json={'parts':['cache'],'token':preview['token']}).raise_for_status().json()['restored']==['cache']
                with file.open('rb') as f:assert hashlib.file_digest(f,'sha256').digest()==expected
                assert not any((data/jobs.WORK).iterdir())
                assert any(p.read_bytes()==b'current' for p in data.glob('.gaze-restore-*-cache/old/opaque.img'))
        finally:
            server.shutdown();thread.join()
