import asyncio
from pathlib import Path

import pytest

from gaze.asr import cpu_worker, local


def test_long_windows(monkeypatch):
    monkeypatch.setattr(cpu_worker, 'RATE', 1)
    monkeypatch.setattr(cpu_worker, '_pcm', lambda _: iter([b'a' * (4000 * 4)]))
    windows = [(offset, len(raw) // 4) for offset, raw in cpu_worker._windows(Path('sample'))]
    assert windows == [(offset, min(180, 4000 - offset)) for offset in range(0, 4000, 177)]
    monkeypatch.setattr(cpu_worker, '_pcm', lambda _: iter([b'a' * (180 * 4)]))
    assert len(list(cpu_worker._windows(Path('sample')))) == 1


@pytest.mark.asyncio
async def test_offline_worker(tmp_path, monkeypatch):
    model = tmp_path / 'model'
    model.mkdir()
    audio = tmp_path / 'sample.m4a'
    audio.touch()
    lib = tmp_path / 'lib'
    lib.mkdir()
    monkeypatch.setenv('PYTHONPATH', str(tmp_path))
    monkeypatch.setenv('LD_LIBRARY_PATH', 'existing')
    (tmp_path / 'stub_dep.py').touch()
    (lib / 'numpy.py').write_text('float32 = float\ndef frombuffer(raw, dtype): return range(len(raw)//4)')
    (lib / 'av.py').write_text('''
from contextlib import nullcontext
from types import SimpleNamespace
def open(source, format):
    assert format == 'mov' and source.read() == b''
    return nullcontext(SimpleNamespace(decode=lambda audio: [SimpleNamespace(), SimpleNamespace()]))
class AudioResampler:
    def __init__(self, format, layout, rate):
        assert (format, layout, rate) == ('flt', 'mono', 16000)
    def resample(self, frame):
        seconds = 1 if frame is None else 90
        return [SimpleNamespace(to_ndarray=lambda: memoryview(bytes(seconds*64000)))]
''')
    (lib / 'faster_whisper.py').write_text('''
import os, stub_dep
from collections import namedtuple
Row = namedtuple('Row', 'start end text')
class WhisperModel:
    def __init__(self, path, device, compute_type, cpu_threads, num_workers, local_files_only):
        assert (device, compute_type, num_workers, local_files_only) == ('cpu','int8',1,True)
        assert os.environ['HF_HUB_OFFLINE'] == '1' and os.environ['LD_LIBRARY_PATH'] == 'existing'
        self.first = True
    def transcribe(self, samples, **options):
        assert not options.get('vad_filter')
        if self.first:
            self.first = False
            assert options.get('language') is None
            assert len(samples) == 180*16000
            return iter([Row(178,180,'测试接缝')]), namedtuple('Info','language')('ja')
        assert options.get('language') == 'ja'
        assert len(samples) == 4*16000
        return iter([Row(0,2,'测试接缝'), Row(2,5,'接缝与尾部')]), None
''', encoding='utf-8')
    with pytest.raises(RuntimeError, match='^本地语音转写失败$'):
        await local.transcribe(audio, model, lambda: False)
    (model / 'tokenizer.json').touch()
    assert await local.transcribe(audio, model, lambda: False) == [
        {'start': 178, 'end': 180, 'text': '测试接缝', 'language': 'ja'},
        {'start': 180, 'end': 181, 'text': '与尾部'},
    ]


@pytest.mark.asyncio
async def test_progress_during_inference(tmp_path, monkeypatch):
    stdout=asyncio.StreamReader()
    messages=[]
    class Process:
        returncode=None
        async def wait(self):
            self.returncode=0
            return 0
        def kill(self):
            stdout.feed_eof()
    proc=Process()
    proc.stdout=stdout
    async def launch(*args, **kwargs):
        stdout.feed_data(b'@1')
        await asyncio.sleep(0)
        stdout.feed_data(b'0\n@30\n')
        return proc
    def report(line):
        messages.append(line)
        stdout.feed_data(b'@60\n[{"text":"private"}]')
        stdout.feed_eof()
    monkeypatch.setattr(asyncio,'create_subprocess_exec',launch)
    rows=await asyncio.wait_for(local.transcribe(tmp_path,tmp_path,lambda:False,duration=60,progress=report),3)
    assert rows==[{'text':'private'}]
    assert '00:30 / 01:00 · 50%' in messages[0] and 'private' not in str(messages)


@pytest.mark.asyncio
@pytest.mark.parametrize('reason', ['cancel', 'task', 'timeout', 'overflow'])
async def test_worker_stopped(monkeypatch, tmp_path, reason):
    started = asyncio.Event()

    class Process:
        stdout = asyncio.StreamReader()
        returncode = None
        waited = False

        def kill(self):
            self.returncode = -1
            self.stdout.feed_eof()

        async def wait(self):
            self.waited = True
            return self.returncode

    proc = Process()

    async def launch(*args, **kwargs):
        started.set()
        return proc

    monkeypatch.setattr(asyncio, 'create_subprocess_exec', launch)
    with pytest.raises(asyncio.CancelledError):
        await local.transcribe(tmp_path, tmp_path, lambda: True)
    assert not started.is_set()
    expected = asyncio.CancelledError
    if reason == 'timeout':
        monkeypatch.setattr(local, 'TIMEOUT', 0.01)
        expected = TimeoutError
    if reason == 'overflow':
        monkeypatch.setattr(local, 'MAX_OUTPUT', 4)
        proc.stdout.feed_data(b'excess')
        expected = RuntimeError
    task = asyncio.create_task(local.transcribe(tmp_path, tmp_path, lambda: reason == 'cancel' and started.is_set()))
    await started.wait()
    if reason == 'task':
        task.cancel()
    with pytest.raises(expected):
        await task
    assert proc.returncode == -1 and proc.waited
