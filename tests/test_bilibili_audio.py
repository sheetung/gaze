"""离线验证匿名音轨、目录隔离与进程停止。"""
import asyncio
import sys
from types import SimpleNamespace

import httpx
import pytest

from gaze.core.media import ProviderStop
from gaze.providers import bilibili_audio as audio

BV = 'BV0000000000'
URL = 'https://cdn.bilivideo.com/test.m4s'


def box(name, data):
    return (8 + len(data)).to_bytes(4, 'big') + name + data


HEADER = box(b'ftyp', b'iso5') + box(b'moov', box(b'trak', box(b'mdia', box(b'hdlr', bytes(8) + b'soun'))))


@pytest.fixture
def process(monkeypatch):
    class Process:
        returncode = 0
        waited = killed = False
        calls = 0

        def kill(self):
            self.killed = True
            self.returncode = -1

        async def wait(self):
            self.waited = True
            return self.returncode

    proc = Process()

    async def spawn(*args, **kwargs):
        from pathlib import Path
        proc.calls += 1
        proc.args, proc.env = args, kwargs['env']
        Path(args[-1]).write_bytes(HEADER)
        return proc

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', spawn)
    monkeypatch.setattr(audio.shutil, 'disk_usage', lambda path: SimpleNamespace(free=1 << 30))
    return proc


@pytest.mark.asyncio
async def test_reuse_cleanup_and_isolation(tmp_path, monkeypatch, process):
    (tmp_path / 'lib').mkdir()
    monkeypatch.setenv('PYTHONPATH', 'app-lib')
    monkeypatch.setenv('COOKIE', 'ignored')
    with pytest.raises(LookupError):
        async with audio.audio_file(BV, 4000, tmp_path, lambda: False) as path:
            assert process.args[0] == sys.executable and process.waited
            assert 'COOKIE' not in process.env and process.env['YTDLP_NO_PLUGINS'] == '1'
            assert process.env['PYTHONPATH'].endswith('app-lib')
            assert str(tmp_path / 'lib') in process.env['PYTHONPATH']
            stale = path.with_name('gaze-bili-' + 'a' * 32 + '.m4a')
            stale.touch()
            other = path.with_name('other.m4a')
            other.touch()
            audio.cleanup_stale(tmp_path)
            assert not stale.exists() and other.exists() and path.read_bytes() == HEADER
            raise LookupError
    assert not path.exists() and other.exists()


@pytest.mark.asyncio
async def test_preflight(tmp_path, process, monkeypatch):
    for bv, duration in [(BV + '/a', 10), ('BV', 20), (BV, 0), (BV, True)]:
        with pytest.raises(RuntimeError, match=audio._ERROR):
            async with audio.audio_file(bv, duration, tmp_path, lambda: False):
                pytest.fail()
    monkeypatch.setattr(audio.shutil, 'disk_usage', lambda path: SimpleNamespace(free=1))
    with pytest.raises(RuntimeError, match=audio._ERROR):
        async with audio.audio_file(BV, 60, tmp_path, lambda: False):
            pytest.fail()
    with pytest.raises(asyncio.CancelledError):
        async with audio.audio_file(BV, 60, tmp_path, lambda: True):
            pytest.fail()
    assert not process.calls


@pytest.mark.asyncio
@pytest.mark.parametrize('code,cancel,error', [(42, False, ProviderStop), (1, False, RuntimeError),
                                              (None, True, asyncio.CancelledError), (None, False, RuntimeError)])
async def test_stop(tmp_path, process, monkeypatch, code, cancel, error):
    monkeypatch.setattr(audio, 'TIMEOUT', 0.01)
    process.returncode = code
    with pytest.raises(error) as exc:
        async with audio.audio_file(BV, 60, tmp_path, lambda: cancel and process.calls > 0):
            pytest.fail()
    assert str(tmp_path) not in str(exc.value)
    assert process.waited and process.killed == (code is None)
    assert not list((tmp_path / 'tmp').iterdir())


@pytest.mark.parametrize('change', [dict(vcodec='avc1'), dict(ext='mp4'), dict(has_drm=True),
                                    dict(url=URL.replace('https', 'http')), dict(filesize=audio.MAX_BYTES + 1),
                                    dict(url='https://cdn.bilivideo.com.example.org/test.m4s'),
                                    dict(url='https://a@cdn.bilivideo.com/test.m4s'), dict(fragments=[{}])])
def test_no_fallback(change):
    fmt = dict(vcodec='none', acodec='mp4a.40.2', ext='m4a', url=URL)
    assert audio._select([fmt]) == URL
    with pytest.raises(ValueError):
        audio._select([fmt | change])


def test_range_and_cookie_isolation(tmp_path):
    def handler(request):
        assert 'cookie' not in request.headers
        start = int(request.headers['range'][6:].split('-')[0])
        data = HEADER[start:start + 32]
        return httpx.Response(206, content=data, headers={'set-cookie': 'fake=1',
                              'content-range': f'bytes {start}-{start + len(data) - 1}/{len(HEADER)}'})

    path = tmp_path / 'track'
    path.touch()
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        audio._download(client, URL, path)
    assert path.read_bytes() == HEADER


@pytest.mark.parametrize('response,error', [
    (httpx.Response(302, headers={'location': 'https://example.org'}), ValueError),
    (httpx.Response(412), ProviderStop), (httpx.Response(429), ProviderStop),
    (httpx.Response(200, content=HEADER.replace(b'soun', b'vide')), ValueError),
    (httpx.Response(200, content=HEADER, headers={'content-length': str(audio.MAX_BYTES + 1)}), ValueError),
    (httpx.Response(200, content=HEADER, headers={'content-length': '1'}), ValueError),
])
def test_reject(tmp_path, response, error):
    path = tmp_path / 'track'
    path.touch()
    with httpx.Client(transport=httpx.MockTransport(lambda req: response)) as client, pytest.raises(error):
        audio._download(client, URL, path)


def test_track(monkeypatch):
    class FakeIE:
        def _download_playinfo(self, bvid, cid):
            assert (bvid, cid) == (BV, 123) and not self.is_logged_in
            return self._download_json(audio._API + 'player/wbi/playurl', bvid)['data']

        def extract_formats(self, info):
            return info['dash']['audio']

    monkeypatch.setitem(sys.modules, 'yt_dlp.extractor.bilibili', SimpleNamespace(BiliBiliIE=FakeIE))
    meta = dict(bvid=BV, cid=123, videos=1, pages=[dict(cid=123, duration=10, page=1)], state=0, rights={})
    play = dict(timelength=10000, dash=dict(audio=[dict(vcodec='none', ext='m4a', acodec='mp4a.40.2', url=URL)]))

    def handler(request):
        data = meta if request.url.path.endswith('/view') else play
        return httpx.Response(200, json=dict(code=0, data=data))

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        assert audio._track(client, BV, 10) == URL
        play['dash']['audio'][0]['backupUrl'] = ['https://cdn.bilivideo.com/other.m4s',
            'https://other.invalid/test.m4s','https://one.bilivideo.com/test.m4s','https://two.bilivideo.com/test.m4s']
        backups=[]
        assert audio._track(client, BV, 10, backups=backups)==URL
        assert backups==['https://one.bilivideo.com/test.m4s']
        for key, value in [('videos', 2), ('bvid', 'other'), ('cid', 456), ('rights', {'pay': 1})]:
            with monkeypatch.context() as patch, pytest.raises(ValueError):
                patch.setitem(meta, key, value)
                audio._track(client, BV, 10)
        with pytest.raises(ValueError):
            audio._track(client, BV, 4000)
        play['v_voucher'] = 'test'
        with pytest.raises(ProviderStop):
            audio._track(client, BV, 10)


@pytest.mark.parametrize('status',[302,412,429])
def test_same_track_only_after_initial_redirect(status,tmp_path,monkeypatch):
    seen=[]
    def track(client,bv,duration,*,backups):
        backups.extend(['https://one.bilivideo.com/test.m4s','https://two.bilivideo.com/test.m4s'])
        return URL
    def handler(request):
        seen.append(request.url.host)
        assert 'cookie' not in request.headers
        if len(seen)<3:
            return httpx.Response(status,headers={'Location':'https://other.invalid/not-allowed','set-cookie':'x=y'})
        return httpx.Response(206,content=HEADER,headers={'Content-Range':f'bytes 0-{len(HEADER)-1}/{len(HEADER)}'})
    monkeypatch.setattr(audio,'_track',track)
    path=tmp_path/'audio';path.touch()
    with httpx.Client(transport=httpx.MockTransport(handler),follow_redirects=False) as client:
        if status==302:
            audio._fetch(client,BV,18,path)
            assert seen==['cdn.bilivideo.com','one.bilivideo.com','two.bilivideo.com'] and path.read_bytes()==HEADER
        else:
            with pytest.raises(ProviderStop):audio._fetch(client,BV,18,path)
            assert len(seen)==1
