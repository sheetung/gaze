"""Logical storage totals and single-use, process-local cleanup previews.

The caller serializes operations with jobs and restore. No path or filename is
accepted from a cleanup request, or exposed by the public results.
"""
from __future__ import annotations

import os
import shutil
import stat
import time
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import NamedTuple
from weakref import WeakKeyDictionary

from ..backup import _CACHE_FILES
from ..providers import bilibili_audio

_CATEGORIES = {
    'database': ('核心数据库', '含观看记录、正文、总结及数据库辅助文件。'),
    'settings': ('设置与授权', '含配置、网关授权与转写授权，不参与清理。'),
    'snapshots': ('预览图缓存', '仅清理可识别的预览拼图，需要时可重新获取。'),
    'frames': ('画面帧缓存', '仅清理已识别的抽帧图片，不删除画面分析结果。'),
    'covers': ('封面缓存', '需要时会重新获取封面。'),
    'exports': ('导出原件', '沿用原有保留策略，不参与本次清理。'),
    'logs': ('运行日志', '请在日志页面管理。'),
    'migrations': ('迁移快照', '升级保护副本，不参与清理。'),
    'rollback': ('恢复回滚', '恢复保护副本，不参与清理。'),
    'models': ('转写模型', '本地识别使用，不参与清理。'),
    'dependencies': ('转写依赖', '取音和本地识别组件，不参与清理。'),
    'temporary': ('转写临时文件', '只清理超过 24 小时且未被占用的已识别临时音轨。'),
    'backup_work': ('备份暂存', '用于创建、下载与恢复预览，完成或过期后由系统回收。'),
    'other': ('其他文件', '未识别或非缓存文件，不参与清理。'),
}
_CLEANABLE = frozenset(('snapshots', 'frames', 'covers', 'temporary'))
_SIDECARS = ('', '-wal', '-shm', '-journal')
_AUDIO_TTL_NS = 24 * 3600 * 1_000_000_000


def _locations(cfg, config_path):
    root = cfg.data_dir.absolute()
    config = Path(config_path).absolute() if config_path is not None else root / 'config.toml'
    return root, (config, config.with_name('gateway-users'))


def _category(path, root, settings):
    if path in settings:
        return 'settings'
    rel = path.relative_to(root)
    first = rel.parts[0]
    if len(rel.parts) == 1:
        if first in ('.digest.sqlite3.lock', '.gaze-maintenance.lock') or first in {'digest.sqlite3' + s for s in _SIDECARS}:
            return 'database'
        if first in {'diagnostics.sqlite3' + s for s in _SIDECARS} or first in ('app.log', 'install.log'):
            return 'logs'
        if first in ('config.toml', 'gateway-users'):
            return 'settings'
    if first == '.digest.sqlite3.migrations':
        return 'migrations'
    if first == '.gaze-backup-work':
        return 'backup_work'
    if first.startswith('.gaze-restore-') or first == '.gaze-restore.pending':
        return 'rollback'
    if first == 'exports':
        return 'exports'
    if first == 'cache':
        name = rel.relative_to('cache').as_posix()
        for kind, pattern in _CACHE_FILES.items():
            if pattern.fullmatch(name):
                return kind
    if first == '.asr' and len(rel.parts) > 1:
        folder = rel.parts[1]
        if folder == 'consent.json' or folder.startswith('.choice-'):
            return 'settings'
        if folder in ('tiny', 'base'):
            return 'models'
        if folder in ('lib', 'extractor'):
            return 'dependencies'
        if folder == 'tmp' and len(rel.parts) == 3 and bilibili_audio._NAME.fullmatch(rel.name):
            return 'temporary'
    return 'other'


def _unsafe(info):
    return not info.st_ino or getattr(info, 'st_file_attributes', 0) & 0x400


def _directory(path):
    info = path.lstat()
    if _unsafe(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError('目录不可用')
    return info.st_dev, info.st_ino


def _parents(path):
    return tuple(_directory(parent) for parent in reversed(path.parents))


class _Stamp(NamedTuple):
    device: int
    inode: int
    size: int
    mtime: int
    ctime: int
    mode: int


def _stamp(info):
    if _unsafe(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError('文件不可用')
    return _Stamp(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_mode)


def _protected(settings):
    # Match by identity as well as path (e.g. short Windows names or '..').
    # A linked configuration could alias a cache, so do not clean in that case.
    identities = set()
    for path in settings:
        try:
            _parents(path)
            identities.add(_stamp(path.lstat())[:2])
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            return None
    return identities


@dataclass(frozen=True, slots=True, repr=False)
class _Entry:
    path: Path
    parents: tuple
    stamp: _Stamp
    kind: str


def _scan(root, settings, result, kinds=None):
    """Walk once, without resolving links. Only visit candidate trees for previews."""
    try:
        ancestors = _parents(root)
        identity = _directory(root)
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        result['skipped'] += 1
        return
    stack = [(root, ancestors, identity)]
    visited = set()
    while stack:
        folder, parents, expected = stack.pop()
        try:
            if expected in visited or _directory(folder) != expected:
                raise ValueError
            visited.add(expected)
            chain = parents + (expected,)
            with os.scandir(folder) as children:
                for child in children:
                    path = folder / child.name
                    if kinds is not None and folder == root and child.name not in ('cache', '.asr'):
                        continue
                    if kinds is not None and folder == root / '.asr' and child.name != 'tmp':
                        continue
                    try:
                        info = path.lstat()
                        if stat.S_ISDIR(info.st_mode) and not _unsafe(info):
                            stack.append((path, chain, (info.st_dev, info.st_ino)))
                        else:
                            stamp = _stamp(info)
                            kind = _category(path, root, settings)
                            if kinds is None or kind in kinds:
                                yield _Entry(path, chain, stamp, kind)
                    except (OSError, ValueError):
                        result['skipped'] += 1
        except (OSError, ValueError):
            result['skipped'] += 1


def classify(cfg, config_path=None) -> dict:
    root, settings = _locations(cfg, config_path)
    rows = {key: dict(key=key, label=label, bytes=0, count=0, cleanable=key in _CLEANABLE, note=note)
            for key, (label, note) in _CATEGORIES.items()}
    result = dict(categories=list(rows.values()), free_bytes=None, total_bytes=None, skipped=0,
                  reclaimable_bytes=0, reclaimable_count=0)
    try:
        _parents(root)
        _directory(root)
        usage = shutil.disk_usage(root)
        result.update(free_bytes=usage.free, total_bytes=usage.total)
    except (OSError, ValueError):
        pass
    external = {}
    for path in set(settings):
        if path.is_relative_to(root):
            continue
        try:
            _parents(path)
            stamp = _stamp(path.lstat())
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            result['skipped'] += 1
        else:
            external[stamp[:2]] = stamp.size
    protected = _protected(settings) or set()
    for entry in _scan(root, settings, result):
        identity = entry.stamp[:2]
        kind = 'settings' if identity in protected or identity in external else entry.kind
        external.pop(identity, None)
        rows[kind]['bytes'] += entry.stamp.size
        rows[kind]['count'] += 1
        if kind in _CLEANABLE and protected is not None:
            if kind == 'temporary':
                try:
                    if not _check(entry):
                        continue
                except (OSError, ValueError):
                    continue
            result['reclaimable_bytes'] += entry.stamp.size
            result['reclaimable_count'] += 1
            rows[kind]['eligible_bytes'] = rows[kind].get('eligible_bytes', 0) + entry.stamp.size
            rows[kind]['eligible_count'] = rows[kind].get('eligible_count', 0) + 1
    for key in _CLEANABLE:
        rows[key].setdefault('eligible_bytes', 0)
        rows[key].setdefault('eligible_count', 0)
    rows['settings']['bytes'] += sum(external.values())
    rows['settings']['count'] += len(external)
    return result


class _Plan:
    __slots__ = ('__weakref__',)

    @property
    def summary(self):
        with _lock:
            _, kinds, entries = _plans[self]
        return dict(bytes=sum(e.stamp.size for e in entries), count=len(entries), kinds=list(kinds))


# Only an issued object can address its immutable manifest. Expired tickets need
# no second eviction mechanism, and changing the response cannot change a plan.
_plans = WeakKeyDictionary()
_lock = Lock()


def _check(entry, *, remove=False):
    path = entry.path
    if _parents(path) != entry.parents:
        return False
    with ExitStack() as stack:
        # Pin the containing directory on Unix, including for the final unlink.
        parent = None
        if os.name == 'posix':
            parent = os.open(path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
            stack.callback(os.close, parent)
            info = os.fstat(parent)
            if (info.st_dev, info.st_ino) != entry.parents[-1]:
                return False
        name = path.name if parent is not None else path
        if _stamp(os.lstat(name, dir_fd=parent)) != entry.stamp:
            return False
        if entry.kind == 'temporary':
            if time.time_ns() - entry.stamp.mtime <= _AUDIO_TTL_NS:
                return False
            flags = os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
            handle = stack.enter_context(os.fdopen(os.open(name, flags, dir_fd=parent), 'r+b'))
            # On Windows fstat and lstat may disagree about whether ctime
            # denotes creation or change time. Compare it only like-for-like.
            opened = _stamp(os.fstat(handle.fileno()))
            if opened[:4] != entry.stamp[:4] or opened.mode != entry.stamp.mode:
                return False
            try:
                bilibili_audio._lock(handle)
            except OSError:
                return False
            if os.name == 'nt':  # The Windows CRT does not open with FILE_SHARE_DELETE.
                handle.close()
        if remove:
            if _parents(path) != entry.parents or _stamp(os.lstat(name, dir_fd=parent)) != entry.stamp:
                return False
            os.unlink(name, dir_fd=parent)
        return True


def plan(cfg, kinds: list[str], config_path=None) -> _Plan:
    if (type(kinds) is not list or not 0 < len(kinds) <= len(_CLEANABLE)
            or any(type(k) is not str or k not in _CLEANABLE for k in kinds)
            or len(set(kinds)) != len(kinds)):
        raise ValueError('请选择有效的清理类别')
    locations = _locations(cfg, config_path)
    protected = _protected(locations[1])
    entries = []
    for entry in _scan(*locations, {'skipped': 0}, kinds):
        if protected is None or entry.stamp[:2] in protected:
            continue
        if entry.kind == 'temporary':
            try:
                if not _check(entry):
                    continue
            except (OSError, ValueError):
                continue
        entries.append(entry)
    ticket = _Plan()
    with _lock:
        _plans[ticket] = locations, tuple(kinds), tuple(entries)
    return ticket


def execute(cfg, plan, config_path=None) -> dict:
    with _lock:
        manifest = _plans.pop(plan, None) if type(plan) is _Plan else None
    if manifest is None or manifest[0] != _locations(cfg, config_path):
        raise ValueError('清理预览已失效，请重新预览')
    (root, settings), kinds, entries = manifest
    protected = _protected(settings)
    result = dict(removed=0, bytes=0, failed=0, skipped=0)
    for entry in entries:
        try:
            if (protected is None or entry.stamp[:2] in protected
                    or entry.kind not in kinds or entry.kind not in _CLEANABLE
                    or _category(entry.path, root, settings) != entry.kind or not _check(entry, remove=True)):
                result['skipped'] += 1
                continue
            result['removed'] += 1
            result['bytes'] += entry.stamp.size
        except (FileNotFoundError, NotADirectoryError, ValueError):
            result['skipped'] += 1
        except OSError:
            result['failed'] += 1
    return result
