"""显式准备本地转写；状态检查不联网、不导入可选依赖。"""

import asyncio
import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import sysconfig
import threading
import time
from collections.abc import Callable
from functools import lru_cache
from importlib.metadata import Distribution
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

_MODELS = {
    'tiny': ('d90ca5fe260221311c53c58e660288d3deb8d356',
             'dcb76c6586fc06cbdac6dd21f14cfd129cc4cdd9dce19bf4ffa62e59cbe6e6d1', 100),
    'base': ('ebe41f70d5b6dfa9166e2c581c45c9c0cfc57b66',
             'd01c3014881c9c6f3133c182f3d2887eb6ca1c789a7538c5c007196857a0a6a9', 180),
}
_PACKAGES = {'yt-dlp': '2026.12.12', 'faster-whisper': '1.2.1', 'av': '15.1.0', 'ctranslate2': '4.9.4'}
_ABI = f'{sys.implementation.cache_tag}-{sysconfig.get_platform()}'
DOCKER_AUDIO = Path('/opt/gaze/extractor')
_MIB = 1024 ** 2
_LIMITS = {'config.json': 64 * 1024, 'tokenizer.json': 5 * _MIB,
           'vocabulary.txt': 2 * _MIB, 'model.bin': 170 * _MIB}
_LOCK = threading.Lock()


def _installed(lib: Path, *, audio_only=False) -> bool:
    if lib.is_symlink() or not lib.is_dir() or (lib / '.abi').read_text() != _ABI:
        return False
    for name, version in _PACKAGES.items():
        if audio_only and name != 'yt-dlp':
            continue
        module = name.replace('-', '_')
        info = lib / f'{module}-{version}.dist-info'
        if info.is_symlink() or (lib / module).is_symlink() or not (lib / module / '__init__.py').is_file():
            return False
        if Distribution.at(info).version != version:
            return False
    return True


@lru_cache(maxsize=16)
def _valid(path: Path, stamp: tuple, digest: str) -> bool:
    # 用文件身份、大小与时间戳缓存校验结果，避免轮询状态反复读大文件。
    with path.open('rb') as stream:
        if path.name == 'model.bin':
            return hashlib.file_digest(stream, 'sha256').hexdigest() == digest
        if path.name == 'vocabulary.txt':
            return len(stream.read().decode().splitlines()) >= 50000
        data = json.load(stream)
        return isinstance(data, dict) and bool(data.get('model') if path.name == 'tokenizer.json' else data)


def _model_ok(folder: Path, model: str) -> bool:
    if folder.is_symlink() or not folder.is_dir():
        return False
    for name, limit in _LIMITS.items():
        path = folder / name
        if path.is_symlink() or not path.is_file():
            return False
        st = path.stat()
        stamp = st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns
        if not 0 < st.st_size <= limit or not _valid(path.absolute(), stamp, _MODELS[model][1]):
            return False
    return True


def _check(fn, *args) -> bool:
    try:
        return fn(*args)
    except Exception:
        return False


def bundled_audio() -> Path | None:
    if os.getenv('GAZE_DOCKER_AUDIO') == '1' and _check(lambda: _installed(DOCKER_AUDIO, audio_only=True)):
        return DOCKER_AUDIO
    return None


def audio_ready(root: Path) -> bool:
    return not root.is_symlink() and (bundled_audio() is not None or any(
        _check(lambda: _installed(root / name, audio_only=True)) for name in ('extractor', 'lib')))


def ready(root: Path, model: str) -> bool:
    return (model in _MODELS and not root.is_symlink() and _check(_installed, root / 'lib')
            and _check(_model_ok, root / model, model))


class _Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        url = urlsplit(newurl)
        if url.scheme != 'https' or url.netloc not in {
            'huggingface.co', 'cdn-lfs.huggingface.co', 'cdn-lfs.hf.co',
            'cas-bridge.xethub.hf.co', 'us.aws.cdn.hf.co', 'eu.aws.cdn.hf.co',
        }:
            raise ValueError
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download(folder: Path, model: str, check: Callable[[], None]) -> None:
    opener = build_opener(ProxyHandler({}), _Redirect())
    base = f'https://huggingface.co/Systran/faster-whisper-{model}/resolve/{_MODELS[model][0]}'
    folder.mkdir()
    for name, limit in _LIMITS.items():
        check()
        with opener.open(f'{base}/{name}', timeout=15) as response, (folder / name).open('xb') as out:
            length = int(response.headers.get('Content-Length', 0))
            if response.status != 200 or not 0 <= length <= limit:
                raise ValueError
            while chunk := response.read1(256 * 1024):
                check()
                if out.tell() + len(chunk) > limit:
                    raise ValueError
                out.write(chunk)
            if length and out.tell() != length:
                raise ValueError
    if not _model_ok(folder, model):
        raise ValueError


def _install(lib: Path, check: Callable[[], None]) -> None:
    audio_only = lib.name == 'extractor'
    env = {k: os.environ[k] for k in ('SYSTEMROOT', 'WINDIR', 'PATH', 'LANG', 'LD_LIBRARY_PATH') if k in os.environ}
    env.update(PIP_CONFIG_FILE=os.devnull, TMPDIR=str(lib.parent), TEMP=str(lib.parent), TMP=str(lib.parent))
    args = [sys.executable, '-I', '-m', 'pip', '--isolated', '--disable-pip-version-check',
            '--no-input', 'install', '--only-binary=:all:', '--no-cache-dir', '--no-compile',
            '--index-url', 'https://pypi.org/simple', '--target', str(lib), '--timeout', '20', '--retries', '2',
            *(f'{k}=={v}' for k, v in _PACKAGES.items() if not audio_only or k == 'yt-dlp')]
    proc = subprocess.Popen(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    try:
        while proc.poll() is None:
            check()
            time.sleep(0.25)
        if proc.returncode:
            raise ValueError
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait()
    (lib / '.abi').write_text(_ABI)
    if not (_installed(lib, audio_only=True) if audio_only else _installed(lib)):
        raise ValueError


def _publish(staged: Path, target: Path) -> None:
    previous = staged.parent / f'old-{target.name}'
    if target.exists():
        target.rename(previous)
    try:
        staged.rename(target)
    except OSError:
        if previous.exists():
            previous.rename(target)
        raise


def prepare(root: Path, model: str, cancelled: Callable[[], bool]) -> None:
    deadline = time.monotonic() + 30 * 60

    def check():
        if cancelled():
            raise asyncio.CancelledError
        if time.monotonic() >= deadline:
            raise TimeoutError

    if model not in _MODELS and model != 'audio':
        raise RuntimeError('不支持的本地语音模型')
    if not _LOCK.acquire(blocking=False):
        raise RuntimeError('正在准备本地转写环境')
    try:
        check()
        root = root.absolute()
        audio_only = model == 'audio'
        lib, folder = root / ('extractor' if audio_only else 'lib'), root / model
        if os.pathsep in str(root) or any(p.is_symlink() or (p.exists() and not p.is_dir())
                                          for p in (root, lib, folder)):
            raise ValueError
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        install = not (audio_ready(root) if audio_only else _check(_installed, lib))
        download = not audio_only and not _check(_model_ok, folder, model)
        need = ((64 if audio_only else 1024) * install + (_MODELS[model][2] if download else 0)) * _MIB
        if not need:
            return
        if shutil.disk_usage(root).free < need:
            raise OSError(errno.ENOSPC, '')
        with TemporaryDirectory(dir=root, prefix='.prepare-') as tmp:
            stage = Path(tmp)
            if install:
                _install(stage / lib.name, check)
            if download:
                _download(stage / model, model, check)
            check()
            if install:
                _publish(stage / lib.name, lib)
            if download:
                _publish(stage / model, folder)
    except TimeoutError:
        raise TimeoutError('本地转写环境准备超时') from None
    except Exception as exc:
        if isinstance(exc, OSError) and exc.errno == errno.ENOSPC:
            raise RuntimeError('本地转写环境可用空间不足') from None
        raise RuntimeError('本地转写环境准备失败，请检查网络和设备兼容性') from None
    finally:
        _LOCK.release()
