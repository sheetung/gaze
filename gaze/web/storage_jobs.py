"""Short-lived, actor-scoped storage tickets and bounded transfer buffers."""
from __future__ import annotations

import os
import re
import secrets
import shutil
import stat
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..backup import BackupError, _check_parents, _fs_entry

CHUNK = 1024 * 1024
TTL = 600
WORK = '.gaze-backup-work'
_STAGE = {'snapshot': '创建数据库快照', 'archive': '压缩备份', 'encrypt': '加密备份',
          'upload': '接收备份', 'decrypt': '解密并验证', 'verify': '校验备份内容',
          'restore_copy': '准备恢复文件', 'restore_swap': '切换并保留旧数据'}
_lock = threading.Lock()
_progress = {}
_tickets = {}


def _private(directory):
    _check_parents(directory)
    info = _fs_entry(directory, directory=True)
    if not info or (os.name != 'nt' and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
        raise BackupError('工作目录不安全，请检查权限')
    return info.st_dev, info.st_ino


def _lease(file):
    if os.name == 'nt':
        import msvcrt
        file.seek(0)
        msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _remove(directory, identity):
    try:
        if _private(directory) == identity:
            shutil.rmtree(directory)
    except (OSError, BackupError):
        # A blocked file can be retried after a restart. Never follow another root.
        pass


def cleanup_stale(data_dir):
    """Only recover our marked, inactive, private workspaces; never touch restore snapshots."""
    base = data_dir / WORK
    try:
        _private(base)
        for path in base.iterdir():
            if not re.fullmatch(r'job-[0-9a-f]{32}', path.name):
                continue
            try:
                identity = _private(path)
                marker = path / '.lease'
                info = _fs_entry(marker)
                if not info or info.st_nlink != 1 or info.st_size != len(path.name):
                    continue
                with marker.open('r+b') as file:
                    _lease(file)
                    file.seek(0)
                    if file.read(64) != path.name.encode('ascii'):
                        continue
                _remove(path, identity)
            except (OSError, BackupError):
                continue
    except (OSError, BackupError):
        return


class Workspace:
    def __init__(self, data_dir):
        directory = data_dir / WORK
        _check_parents(directory)
        directory.mkdir(mode=0o700, exist_ok=True)
        _private(directory)
        self.path = directory / ('job-' + uuid.uuid4().hex)
        self.path.mkdir(mode=0o700)
        self.identity = _private(self.path)
        self.lease = (self.path / '.lease').open('x+b')
        try:
            _lease(self.lease)
            self.lease.write(self.path.name.encode('ascii'))
            self.lease.flush()
        except BaseException:
            self.close()
            raise

    def close(self):
        self.lease.close()
        _remove(self.path, self.identity)


@dataclass
class Ticket:
    actor: str
    kind: str
    value: Any
    expires: float
    workspace: Workspace | None = None
    timer: threading.Timer | None = None

    def close(self):
        if self.timer:
            self.timer.cancel()
        if self.workspace:
            self.workspace.close()


def discard(token):
    with _lock:
        ticket = _tickets.pop(token, None)
    if ticket:
        ticket.close()


def issue(actor, kind, value, workspace=None):
    token = secrets.token_urlsafe(32)
    ticket = Ticket(actor, kind, value, time.monotonic()+TTL, workspace)
    timer = ticket.timer = threading.Timer(TTL, discard, args=(token,))
    timer.daemon = True
    with _lock:
        # Replace the previous preview for this user only. Bound total idle staging.
        old = [k for k,v in _tickets.items() if v.actor == actor and v.kind == kind]
        if len(_tickets)-len(old) >= 6:
            raise BackupError('待处理的备份较多，请在十分钟后重试')
        stale = [_tickets.pop(k) for k in old]
        _tickets[token] = ticket
    for item in stale:
        item.close()
    try:
        timer.start()
    except RuntimeError:
        discard(token)
        raise BackupError('无法签发临时凭证') from None
    return token


@contextmanager
def consume(actor, kind, token):
    with _lock:
        item = _tickets.get(token) if isinstance(token, str) else None
        if not item or item.actor != actor or item.kind != kind:
            raise BackupError('操作凭证无效或已过期，请重新预览或创建')
        del _tickets[token]
    try:
        if time.monotonic() >= item.expires:
            raise BackupError('操作已过期，请重新预览或创建')
        if item.workspace and _private(item.workspace.path) != item.workspace.identity:
            raise BackupError('暂存目录已改变，请重新操作')
        yield item.value
    finally:
        item.close()


@contextmanager
def operation(actor, op_id):
    if op_id and not re.fullmatch('[0-9a-f]{32}', op_id):
        raise BackupError('进度标识无效')
    key = actor, op_id

    def update(stage, done, total):
        if not op_id:
            return
        with _lock:
            _progress[key] = dict(stage=_STAGE.get(stage, '处理中'), done=int(done), total=int(total),
                                  unit='steps' if stage == 'restore_swap' else 'bytes')
    try:
        update('init', 0, 0)
        yield update
    finally:
        with _lock:
            _progress.pop(key, None)


def progress(actor, op_id):
    with _lock:
        return _progress.get((actor, op_id), dict(stage='准备中', done=0, total=0, unit='bytes'))


def receive(stream, length, path: Path, update):
    if length <= 0:
        raise BackupError('请求体为空')
    reserve = 32 * CHUNK
    if length + reserve > shutil.disk_usage(path.parent).free:
        raise BackupError('空间不足，无法安全接收备份，请先释放空间')
    done = 0
    with path.open('xb') as dst:
        while done < length:
            if done % (16*CHUNK) == 0 and shutil.disk_usage(path.parent).free < reserve + length - done:
                raise BackupError('可用空间不足，上传已停止')
            buf = stream.read(min(CHUNK, length - done))
            if not buf:
                raise BackupError('上传未完成，请重新选择文件')
            dst.write(buf)
            done += len(buf)
            update('upload', done, length)


def fingerprint(path):
    info = _fs_entry(path)
    if not info or info.st_nlink != 1 or not stat.S_ISREG(info.st_mode):
        raise BackupError('备份文件已不可用')
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns
