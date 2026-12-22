"""一次音轨一次短生命周期 CPU 子进程；主应用不导入推理依赖。"""

import asyncio
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

MAX_OUTPUT = 8 * 1024 * 1024
TIMEOUT = 2 * 60 * 60


async def _receive(proc: asyncio.subprocess.Process, position) -> list[dict]:
    data = bytearray()
    while chunk := await proc.stdout.read(65536):
        data.extend(chunk)
        while data.startswith(b'@'):
            end = data.find(b'\n')
            if end == -1 and len(data) <= 8:
                break
            if not 1 < end <= 8 or not data[1:end].isdigit():
                raise ValueError
            position(int(data[1:end]))
            del data[:end+1]
        if len(data) > MAX_OUTPUT:
            raise ValueError
    if await proc.wait() != 0:
        raise RuntimeError
    rows = json.loads(data)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError
    return rows


def clock_label(seconds):
    return '%02d:%02d' % divmod(int(seconds), 60)


async def _run(audio: Path, model_dir: Path, cancelled: Callable[[], bool], duration, progress) -> list[dict]:
    env = {k: os.environ[k] for k in ('SYSTEMROOT', 'WINDIR', 'PYTHONPATH', 'LD_LIBRARY_PATH',
                                     'PATH', 'LANG', 'TEMP', 'TMP', 'TMPDIR') if k in os.environ}
    lib = model_dir.parent / 'lib'
    if lib.is_dir():
        env['PYTHONPATH'] = os.pathsep.join(filter(None, (str(lib.absolute()), env.get('PYTHONPATH'))))
    env.update(HF_HOME=str(model_dir.parent / 'hf'), HF_HUB_OFFLINE='1', HF_HUB_DISABLE_TELEMETRY='1', OPENBLAS_NUM_THREADS='1',
               OMP_NUM_THREADS='2', MKL_NUM_THREADS='1')
    proc = await asyncio.create_subprocess_exec(
        sys.executable, '-B', '-s', '-m', 'gaze.asr.cpu_worker', str(audio), str(model_dir),
        env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS if os.name == 'nt' else 0,
    )
    started = last_report = time.monotonic()
    previous = current = 0

    def position(seconds):
        nonlocal current
        current = max(current, seconds)

    reader = asyncio.create_task(_receive(proc, position))
    try:
        while not reader.done():
            await asyncio.wait({reader}, timeout=0.25)
            if cancelled():
                raise asyncio.CancelledError
            now = time.monotonic()
            percent = min(99, int(current * 100 / duration)) if duration else 0
            if not reader.done() and (percent >= previous + 10 or now - last_report >= 30):
                status = (f'{clock_label(min(current, duration))} / {clock_label(duration)} · {percent}%'
                          if current and duration else '等待首段识别结果')
                progress(f'本地 CPU 转写 · {status} · 已运行 {clock_label(now - started)}')
                last_report, previous = now, percent
        return reader.result()
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
        reader.cancel()
        await asyncio.gather(reader, return_exceptions=True)
        # 超限时 StreamReader 可能已暂停管道，先丢弃残留，避免 wait 卡住。
        while await proc.stdout.read(65536):
            pass
        await proc.wait()


async def transcribe(audio: Path, model_dir: Path, cancelled: Callable[[], bool], *,
                     duration: int = 0, progress: Callable[[str], None] = lambda _: None) -> list[dict]:
    """返回按秒计的 start、end、text 字典列表；不向调用方暴露底层异常。"""
    if cancelled():
        raise asyncio.CancelledError
    try:
        async with asyncio.timeout(TIMEOUT):
            return await _run(audio, model_dir, cancelled, duration, progress)
    except TimeoutError:
        raise TimeoutError('本地语音转写超时') from None
    except Exception:
        raise RuntimeError('本地语音转写失败') from None
