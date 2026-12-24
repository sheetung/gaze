"""Device-local choices. Never serialized into the database, TOML or backups."""
from __future__ import annotations

import asyncio
import json
import os
import platform
import stat
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from . import runtime

VERSION = '1.1'
RECIPIENT = 'bcut-m4a-test-1'
ONLINE_AVAILABLE = True
_lock = threading.RLock()
_pending = {}
_errors = {}


@dataclass(frozen=True)
class Choices:
    accepted: bool = False
    online: bool = False
    local: bool = False
    model: str = 'tiny'
    revision: int = 0
    granted: bool = False


def _safe(root):
    info = root.lstat()
    return stat.S_ISDIR(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400


def read(root: Path) -> Choices:
    default = Choices(model='tiny' if platform.machine().lower() in ('arm64', 'aarch64') else 'base')
    path = root / 'consent.json'
    try:
        if not _safe(root) or not stat.S_ISREG(path.lstat().st_mode) or path.stat().st_size > 2048:
            return default
        data = json.loads(path.read_text(encoding='utf8'))
        if not isinstance(data, dict) or data.get('version') not in ('1.0', VERSION) or data.get('accepted') is not True:
            return default
        if data['model'] not in ('tiny', 'base') or type(data['revision']) is not int:
            return default
        granted = ONLINE_AVAILABLE and data['version'] == VERSION and data.get('recipient') == RECIPIENT
        return Choices(True, granted and data.get('online') is True,
                       data.get('local') is True, data['model'], data['revision'], granted)
    except (ValueError, KeyError, OSError, RecursionError):
        return default


def validate(root: Path, body: dict):
    if not isinstance(body, dict):
        raise ValueError('转写选项无效')
    body = body.copy()
    recipient = body.pop('recipient', None)
    current = read(root)
    if recipient is None:
        recipient = RECIPIENT if current.granted else ''
    if recipient not in ('', RECIPIENT):
        raise ValueError('接收方已变更，请重新确认')
    if (set(body) != {'version', 'accepted', 'online', 'local', 'model'} or body['version'] != VERSION
            or any(type(body[k]) is not bool for k in ('accepted', 'online', 'local'))
            or body['model'] not in ('tiny', 'base')):
        raise ValueError('设置无效或协议已更新，请刷新页面')
    if not body['accepted'] and (body['online'] or body['local']):
        raise ValueError('请先阅读并确认协议')
    if not body['accepted']:
        recipient = ''
    if (body['online'] and not recipient) or (recipient and not ONLINE_AVAILABLE):
        raise ValueError('请先在「设置 → 关于」中授权在线语音转写服务')
    return dict(body, recipient=recipient)


def save(root: Path, body: dict):
    with _lock:
        body = validate(root, body)
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if not _safe(root):
            raise OSError
        fd, tmp = tempfile.mkstemp(dir=root, prefix='.choice-')
        try:
            with os.fdopen(fd, 'w', encoding='utf8') as stream:
                json.dump(dict(body, revision=time.time_ns()), stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(tmp, root / 'consent.json')
        finally:
            Path(tmp).unlink(missing_ok=True)
        _errors.pop(root, None)
        if body['online'] and not runtime.audio_ready(root):
            try:
                prepare(root, audio_only=True)
            except ValueError:
                _errors[root] = '取音组件未准备，请重试。'


def status(root: Path, admin: bool):
    with _lock:
        opts = read(root)
        values = asdict(opts)
        values.pop('revision')
        return dict(ok=True, admin=admin, version=VERSION, **values, online_available=ONLINE_AVAILABLE,
                    recipient=RECIPIENT, audio_ready=runtime.audio_ready(root) if opts.online else False,
                    ready=opts.local and runtime.ready(root, opts.model), preparing=root in _pending,
                    error=_errors.get(root, ''), download_mb=75 if opts.model == 'tiny' else 145)


def is_preparing(root: Path) -> bool:
    with _lock:
        return root in _pending


def prepare(root: Path, audio_only=False):
    with _lock:
        opts = read(root)
        if not opts.local and not opts.online:
            raise ValueError('请先保存本地转写设置')
        audio_only = audio_only or not opts.local
        if root in _pending or (runtime.audio_ready(root) if audio_only else runtime.ready(root, opts.model)):
            return
        _errors.pop(root, None)

        def work():
            try:
                runtime.prepare(root, 'audio' if audio_only else opts.model, lambda: read(root) != opts)
            except asyncio.CancelledError:
                pass
            except (RuntimeError, TimeoutError) as exc:
                with _lock:
                    if read(root) == opts:
                        _errors[root] = ('本地空间不足，请释放空间后重试。' if '空间不足' in str(exc) else
                                         '下载超时，请稍后重试。' if isinstance(exc, TimeoutError) else
                                         '准备失败，请检查网络、Python pip 和平台支持后重试。')
            except Exception:
                with _lock:
                    if read(root) == opts:
                        _errors[root] = '准备失败，请检查磁盘空间、网络、Python pip 和平台支持后重试。'
            finally:
                with _lock:
                    _pending.pop(root, None)
                    current = read(root)
                    if current != opts and current.online and not runtime.audio_ready(root):
                        prepare(root, audio_only=True)

        job = threading.Thread(target=work, name='gaze-model-prepare', daemon=True)
        _pending[root] = job
        try:
            job.start()
        except RuntimeError:
            _pending.pop(root, None)
            raise ValueError('无法启动组件准备任务') from None
