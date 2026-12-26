import asyncio
import hashlib
import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from gaze.asr import runtime as rt


def test_image_extractor_only_for_docker(tmp_path, monkeypatch):
    from gaze.providers import bilibili_audio

    image = tmp_path / 'image'
    root = tmp_path / 'data' / '.asr'
    monkeypatch.setattr(rt, 'DOCKER_AUDIO', image)
    monkeypatch.delenv('GAZE_DOCKER_AUDIO', raising=False)
    version = rt._PACKAGES['yt-dlp']
    (image / 'yt_dlp').mkdir(parents=True)
    (image / 'yt_dlp' / '__init__.py').touch()
    (image / '.abi').write_text(rt._ABI)
    info = image / f'yt_dlp-{version}.dist-info'
    info.mkdir()
    (info / 'METADATA').write_text(f'Name: yt-dlp\nVersion: {version}\n')
    assert not rt.audio_ready(root)  # 飞牛和手动部署即使存在同名目录也不使用
    monkeypatch.setenv('GAZE_DOCKER_AUDIO', '1')
    assert rt.audio_ready(root) and not rt.ready(root, 'tiny')
    monkeypatch.setattr(rt, '_install', lambda *_: pytest.fail('unexpected pip'))
    rt.prepare(root, 'audio', lambda: False)
    assert not list(root.iterdir())
    (root / 'extractor').mkdir()
    (root / 'tmp').mkdir()
    audio = root / 'tmp' / 'demo.m4a'

    async def fake_worker(*args, env, **kwargs):
        assert env['PYTHONPATH'].split(rt.os.pathsep)[0] == str(image)
        assert str(root / 'extractor') not in env['PYTHONPATH'].split(rt.os.pathsep)
        audio.write_bytes(b'demo')
        return SimpleNamespace(returncode=0, wait=lambda: asyncio.sleep(0))

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', fake_worker)
    asyncio.run(bilibili_audio._run('demo', 1, audio, lambda: False))
    (image / '.abi').write_text('other')
    assert not rt.audio_ready(root)
    (image / '.abi').write_text(rt._ABI)
    (info / 'METADATA').write_text('Name: yt-dlp\nVersion: 0\n')
    assert not rt.audio_ready(root)


@pytest.fixture
def offline(tmp_path, monkeypatch):
    calls = []
    files = {'model.bin': b'weights', 'tokenizer.json': b'{"model":{"type":"BPE"}}',
             'config.json': b'{"lang_ids":[1]}', 'vocabulary.txt': b'word\n' * 51000}
    revision = rt._MODELS['tiny'][0]
    monkeypatch.setitem(rt._MODELS, 'tiny', (revision, hashlib.sha256(files['model.bin']).hexdigest(), 100))
    monkeypatch.setattr(rt.shutil, 'disk_usage', lambda _: SimpleNamespace(free=2**32))

    def fetch(url, timeout):
        assert url.startswith(f'https://huggingface.co/Systran/faster-whisper-tiny/resolve/{revision}/')
        assert 0 < timeout <= 30
        name = url.rsplit('/', 1)[1]
        calls.append(name)
        stream = io.BytesIO(files[name])
        stream.status = 200
        stream.headers = {'Content-Length': str(len(files[name]))}
        return stream

    def launch(args, env, **kwargs):
        calls.append('pip')
        assert args[:4] == [rt.sys.executable, '-I', '-m', 'pip']
        assert '--isolated' in args and '--only-binary=:all:' in args
        assert args[args.index('--index-url') + 1] == 'https://pypi.org/simple'
        assert env['PIP_CONFIG_FILE'] == rt.os.devnull and 'PIP_EXTRA_INDEX_URL' not in env
        target = Path(args[args.index('--target') + 1])
        assert target.parent.parent == tmp_path and target.name == 'lib'
        for name, version in rt._PACKAGES.items():
            assert f'{name}=={version}' in args
            module = name.replace('-', '_')
            (target / module).mkdir(parents=True)
            (target / module / '__init__.py').touch()
            info = target / f'{module}-{version}.dist-info'
            info.mkdir()
            (info / 'METADATA').write_text(f'Name: {name}\nVersion: {version}\n')
        return SimpleNamespace(poll=lambda: 0, returncode=0, wait=lambda: 0)

    monkeypatch.setenv('PIP_EXTRA_INDEX_URL', 'https://example.invalid/')
    monkeypatch.setattr(rt, 'build_opener', lambda *_: SimpleNamespace(open=fetch))
    monkeypatch.setattr(rt.subprocess, 'Popen', launch)
    return calls, files


def test_prepare_reuse_and_repair(tmp_path, offline):
    calls, files = offline
    assert not rt.ready(tmp_path, 'tiny') and not calls
    rt.prepare(tmp_path, 'tiny', lambda: False)
    assert calls == ['pip', *rt._LIMITS] and rt.ready(tmp_path, 'tiny')
    assert not rt.ready(tmp_path, 'base')
    calls.clear()
    rt.prepare(tmp_path, 'tiny', lambda: False)
    assert not calls
    (tmp_path / 'lib' / '.abi').write_text('other')
    assert not rt.ready(tmp_path, 'tiny')
    rt.prepare(tmp_path, 'tiny', lambda: False)
    assert calls == ['pip']
    (tmp_path / 'lib' / 'av-15.1.0.dist-info' / 'METADATA').write_text('Version: 0\n')
    assert not rt.ready(tmp_path, 'tiny')
    rt.prepare(tmp_path, 'tiny', lambda: False)
    assert calls == ['pip', 'pip']
    (tmp_path / 'tiny' / 'model.bin').write_bytes(b'changed')
    assert not rt.ready(tmp_path, 'tiny')
    rt.prepare(tmp_path, 'tiny', lambda: False)
    assert calls[2:] == list(rt._LIMITS) and rt.ready(tmp_path, 'tiny')
    assert (tmp_path / 'tiny' / 'model.bin').read_bytes() == files['model.bin']


@pytest.mark.parametrize('filename,bad', [('model.bin', b'bad'), ('config.json', b'not-json'),
                                         ('tokenizer.json', b''), ('vocabulary.txt', b'x' * (2**21 + 1))])
def test_reject_bad_download(tmp_path, offline, filename, bad):
    _, files = offline
    files[filename] = bad
    with pytest.raises(RuntimeError, match='^本地转写环境准备失败'):
        rt.prepare(tmp_path, 'tiny', lambda: False)
    assert not list(tmp_path.iterdir())


def test_guard_and_cleanup(tmp_path, offline, monkeypatch):
    calls, _ = offline
    for model in ('../tiny', 'lib', '--extra-index-url'):
        assert not rt.ready(tmp_path, model)
        with pytest.raises(RuntimeError):
            rt.prepare(tmp_path, model, lambda: False)
    with pytest.raises(asyncio.CancelledError):
        rt.prepare(tmp_path, 'tiny', lambda: True)
    assert not calls
    with pytest.raises(asyncio.CancelledError):
        rt.prepare(tmp_path, 'tiny', lambda: 'model.bin' in calls)
    assert not list(tmp_path.iterdir())
    monkeypatch.setattr(rt.shutil, 'disk_usage', lambda _: SimpleNamespace(free=1))
    calls.clear()
    with pytest.raises(RuntimeError, match='空间不足'):
        rt.prepare(tmp_path, 'tiny', lambda: False)
    assert not calls


@pytest.mark.parametrize('cancel', [True, False])
def test_kill_pip(tmp_path, offline, monkeypatch, cancel):
    events = []
    proc = SimpleNamespace(poll=lambda: None, kill=lambda: events.append('kill'), wait=lambda: events.append('wait'))

    def start(*args, **kwargs):
        events.append('start')
        return proc

    monkeypatch.setattr(rt.subprocess, 'Popen', start)
    monkeypatch.setattr(rt.time, 'monotonic', lambda: 9999 if events else 0)
    with pytest.raises(asyncio.CancelledError if cancel else TimeoutError):
        rt.prepare(tmp_path, 'tiny', lambda: cancel and bool(events))
    assert events == ['start', 'kill', 'wait'] and not list(tmp_path.iterdir())


def test_redirect_and_error_redaction(tmp_path, offline, monkeypatch):
    for url in ('http://huggingface.co/a', 'https://example.invalid/a', 'https://huggingface.co@127.0.0.1/'):
        with pytest.raises(ValueError):
            rt._Redirect().redirect_request(None, None, 302, '', {}, url)

    def fail(*args):
        raise OSError('private details')

    monkeypatch.setattr(rt, 'build_opener', fail)
    with pytest.raises(RuntimeError) as error:
        rt.prepare(tmp_path, 'tiny', lambda: False)
    assert 'private' not in str(error.value) and not list(tmp_path.iterdir())
