"""Offline smoke test using packaged Python files and disposable data, not fnOS itself."""
import io
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tarfile
import tempfile


def check(version, phase):
    import socket
    import threading
    import httpx

    connect = socket.socket.connect

    def loopback(sock, address):
        if address[0] != '127.0.0.1':
            raise OSError('test forbids external requests')
        return connect(sock, address)

    socket.socket.connect = loopback
    import gaze
    from gaze.web import app
    app._local_ipv4 = lambda: ['127.0.0.1']
    assert gaze.__version__ == version and Path(gaze.__file__).resolve().is_relative_to(Path.cwd())
    cfg = app._load_cfg()
    assert cfg.data_dir.resolve() == Path(os.environ['GAZE_DATA_DIR'])
    with app.Store(cfg.db_path) as store:
        if phase == 'old':
            store.set_meta('asr_test_marker', 'preserved')
            store.save_transcript('BV0000000000', source='cc', language='zh', text='example ' * 30)
        assert store.get_meta('asr_test_marker') == 'preserved'
        assert store.get_transcript('BV0000000000')['text'] == 'example ' * 30
    if phase == 'old':
        return
    from gaze.providers.bilibili_audio import cleanup_stale
    root = cfg.data_dir / '.asr'
    cleanup_stale(root)
    with app.ThreadingHTTPServer(('127.0.0.1', 0), app.Handler) as srv:
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx.Client(base_url=f'http://127.0.0.1:{srv.server_port}', trust_env=False, timeout=6) as c:
                assert c.get('/api/asr/status').status_code == 401
                c.auth = ('gaze', os.environ['GAZE_PANEL_TOKEN'])
                status = c.get('/api/asr/status').json()
                assert status['admin'] and not status['online']
                assert c.get('/api/state').json()['app']['version'] == version
                html = c.get('/').text
                assert 'speechDialog' in html
                if version in ('0.12.3','0.12.4') or version.startswith('0.13.'):
                    assert 'aboutHomepage' in html and 'aboutGithub' not in html and '项目源码' not in html
                body = dict(accepted=True, local=True, online=False, model='tiny', version=status['version'])
                if phase == 'upgrade':
                    assert not status['accepted'] and not status['local']
                    assert c.post('/api/asr/settings', json=body | {'online': True}).status_code == 400
                    assert c.post('/api/asr/settings', json=body).json()['local']
                    assert not (root / 'lib').exists()
                    (root / 'tmp').mkdir()
                    (root / 'tmp' / ('gaze-bili-' + 'f'*32 + '.m4a')).touch()
                    (root / 'tmp' / 'unrelated.m4a').touch()
                elif phase == 'restart':
                    assert status['local'] and status['accepted'] and not status['ready']
                    assert not status['granted'] and status['online_available']
                    assert c.post('/api/config', json={'speech':body | {'online':True}}).status_code == 400
                    assert c.post('/api/config', json={'speech':body}).json()['speech']['local']
                    assert [x.name for x in (root / 'tmp').iterdir()] == ['unrelated.m4a']
                    old_archive = cfg.data_dir.parent / 'previous.gazebak'
                    if version in ('0.14.1','0.14.2'):
                        from gaze.fetch import account
                        import base64
                        state=c.get('/api/account/status').raise_for_status().json()
                        assert state['configured'] and state['owner_uid']=='42' and state['qr_available']
                        key='a'*32
                        url='https://account.bilibili.com/h5/account-h5/auth/scan-web?navhide=1&callback=close&qrcode_key='+key+'&from='
                        account._passport=lambda:({'url':url,'qrcode_key':key},{})
                        before=app._config_path().read_bytes()
                        qr=c.post('/api/account/start',json={'method':'qr'}).raise_for_status().json()
                        assert qr['state']=='waiting' and b'<svg' in base64.b64decode(qr['qr_svg'])
                        c.post('/api/account/cancel',json={'token':qr['token']}).raise_for_status()
                        assert before==app._config_path().read_bytes()
                        if version=='0.14.1':
                            return
                        assert 'id="accountAdvanced"' in html
                        async def verified(session,expected):
                            assert expected==42
                            return account.Candidate(42,'示例',session)
                        account.verify=verified
                        identity=c.post('/api/account/start',json={'method':'current'}).raise_for_status().json()
                        assert identity['uid']=='42' and not identity['require_uid']
                        c.post('/api/account/cancel',json={'token':identity['token']}).raise_for_status()
                        assert before==app._config_path().read_bytes()
                        c.post('/api/account/logout',json={}).raise_for_status()
                        body.update(accepted=False,local=False)
                        assert not c.post('/api/asr/settings',json=body).json()['accepted']
                        return
                    if version == '0.12.4':
                        # 0.12.4 rejected the normal [] (every day) during export.
                        c.post('/api/config',json={'schedule':{'days':['mon']}}).raise_for_status()
                        response = c.post('/api/backup/create', json={'scope':'all', 'password':'fixture-only'})
                        if response.status_code != 200:
                            raise AssertionError(response.json().get('error'))
                        assert response.content.startswith(b'GAZEBK01')
                        old_archive.write_bytes(response.content)
                    if version in ('0.13.1', '0.13.2', '0.13.3', '0.13.4'):
                        assert 'storageProtected' not in html and 'reportDaysHint' not in html
                    if version in ('0.13.2','0.13.3','0.13.4'):
                        assert 'arcCache' in html and 'storageManage' in html and 'reportManage' in html
                    if version in ('0.13.3','0.13.4'):
                        assert 'reportExport' in html and 'reportDownloadApply' in html
                    if version == '0.13.4':
                        assert 'prefModels' in html and 'renderHtml' in html and 'skipUnderSec' not in html
                        rules = dict(skip_under_sec=23, skip_watched_under_sec=5, max_videos_per_day=47)
                        c.post('/api/config',json={'digest':rules}).raise_for_status()
                        for enabled in (False, True):
                            result = c.post('/api/config',json={'render':{'render_html':enabled}}).raise_for_status().json()['config']
                            assert result['render']['render_html'] == enabled
                            assert all(result['digest'][k] == v for k,v in rules.items())
                    if not version.startswith(('0.13.', '0.14.')):
                        return  # keep the saved choice for the next package
                    assert c.get('/api/backup/status').json()['streaming']
                    assert c.get('/api/storage').json()['inventory']['categories']
                    headers = {'Content-Type':'application/octet-stream', 'X-Gaze-Backup-Password':'fixture-only'}
                    with old_archive.open('rb') as src:
                        preview = c.post('/api/backup/preview', content=src, headers=headers).raise_for_status().json()
                    assert preview['manifest']['app_version'] == '0.12.4'
                    original = (root / 'consent.json').read_bytes()
                    restored = c.post('/api/backup/restore',json={'token':preview['token'], 'parts':['data','settings']})
                    assert restored.raise_for_status().json()['ok'] and (root / 'consent.json').read_bytes() == original
                    assert (root / 'tmp' / 'unrelated.m4a').is_file()
                    assert app._load_cfg().schedule.days == ['mon']
                    c.post('/api/config',json={'schedule':{'days':[]}}).raise_for_status()
                    result = c.post('/api/backup/prepare',json={'scope':'compact','password':'fixture-only'}).json()
                    blob = c.get('/api/backup/download',params={'token':result['token']}).raise_for_status().content
                    assert blob.startswith(b'GAZEBK02') and len(blob)==result['size']
                    if version != '0.14.0':
                        return
                    assert 'id="accountQr"' in html and 'id="accountProof"' in html
                    assert c.get('/api/account/status').raise_for_status().json()['qr_available']
                    from gaze.fetch import account
                    from dataclasses import replace
                    from gaze.account_owner import AccountError
                    async def verify(settings, expected):
                        uid = 42 if settings.sessdata=='unit-A' else 43
                        if expected and uid!=expected:
                            raise AccountError('mismatch')
                        return account.Candidate(uid,'示例',settings)
                    account.verify=verify
                    account.start_qr=lambda:('offline','example')
                    account.poll_qr=lambda _,s:('confirmed',replace(s,sessdata='unit-A'))
                    token=c.post('/api/account/start',json={'method':'qr'}).raise_for_status().json()['token']
                    verified=c.post('/api/account/poll',json={'token':token}).raise_for_status().json()
                    assert verified['uid']=='42' and not app._load_cfg().bilibili.has_login
                    assert c.post('/api/account/confirm',json={'token':token,'uid':'43'}).status_code==400
                    c.post('/api/account/confirm',json={'token':token,'uid':'42'}).raise_for_status()
                    assert c.post('/api/account/start',json={'method':'manual','sessdata':'unit-B'}).status_code==400
                    assert 'id="reportRange"' in html
                    assert 'id="reportCalendar"' in html
                    assert 'id="reportDownloadMd"' in html and html.count('id="reportDatePick"') == 1
                    assert 'id="reportCalendar" hidden' in html and 'id="reportFormat"' not in html
                else:
                    assert not status['accepted'] and not status['local']
                    if version=='0.14.2':
                        account_state=c.get('/api/account/status').raise_for_status().json()
                        assert account_state['owner_uid']=='42' and not account_state['configured']
                    assert c.post('/api/asr/prepare', json={}).status_code == 400
        finally:
            srv.shutdown()
            thread.join()


def main():
    if not __debug__:
        raise SystemExit('Requires Python assertions')
    project = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory(dir=project / '.work', prefix='signed-asr-smoke-') as d:
        root = Path(d)
        env = {k: v for k, v in os.environ.items() if k in ('SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP')}
        env.update(GAZE_PANEL_TOKEN=secrets.token_hex(16), GAZE_DATA_DIR=str(root / 'data'),
                   GAZE_CONFIG_PATH=str(root / 'config.toml'))
        for ver in ['0.11.2', *[f'0.12.{n}' for n in range(5)], *[f'0.13.{n}' for n in range(11)], '0.14.0','0.14.1','0.14.2']:
            cwd = root / ver
            cwd.mkdir()
            with tarfile.open(project / 'dist' / f'com.gaze-{ver}-signed.fpk') as package:
                raw = package.extractfile(next(x for x in package if x.name.removeprefix('./') == 'app.tgz')).read()
            with tarfile.open(fileobj=io.BytesIO(raw)) as app:
                for member in app:
                    name = member.name.removeprefix('./')
                    if member.isfile() and name.startswith(('gaze/','lib/segno/')):
                        name=name.removeprefix('lib/')
                        dest = (cwd / name).resolve()
                        assert dest.is_relative_to(cwd / 'gaze') or dest.is_relative_to(cwd / 'segno')
                        dest.parent.mkdir(exist_ok=True, parents=True)
                        dest.write_bytes(app.extractfile(member).read())
            code = 'import runpy,sys; runpy.run_path(sys.argv[1])["check"](*sys.argv[2:])'
            for phase in {'0.11.2':['old'], '0.12.0':['upgrade'], '0.14.2':['restart','revoked']}.get(ver, ['restart']):
                subprocess.run([sys.executable, '-B', '-X', 'utf8', '-c', code, str(Path(__file__).resolve()), ver, phase],
                               env=env, cwd=cwd, timeout=30, check=True)
                print(ver, phase, 'OK', flush=True)
    assert not root.exists()


if __name__ == '__main__':
    main()
