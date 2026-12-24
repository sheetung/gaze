"""Same-volume restore staging and restartable undo under exclusive access.

The pending record is an undo intent, not a list of paths. An absent record
means no live change was started or the operation finished. Never discover
or clean unrelated runs by scanning a directory.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import tempfile
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from ..backup import BackupError, PARTS, _check_parents, _fs_entry, _json_pairs
from . import manager
from .schema import SCHEMA_VERSION

_ERROR = '恢复状态不确定，已停止写入。请保留数据、配置和恢复副本，检查文件是否被其他程序改动后再启动。'
_MARKER = '.gaze-restore.pending'
_SUFFIXES = ('-wal', '-shm', '-journal', '')


@contextmanager
def storage_session(data_dir):
    """Keep CLI writers out of panel maintenance; separate from SQLite's short open lock."""
    lock = data_dir.absolute() / '.gaze-maintenance.lock'
    _check_parents(lock)
    lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    existing = _fs_entry(lock)
    if existing and existing.st_nlink != 1:
        raise BackupError('存储维护锁不可用')
    with lock.open('a+b') as handle:
        try:
            if os.name == 'nt':
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise BackupError('另一个进程正在处理数据，请稍后再试') from None
        yield


def _require(condition):
    if not condition:
        raise BackupError(_ERROR)


def _private(path, *, directory=False):
    info = _fs_entry(path, directory=directory)
    _require(info and (directory or info.st_nlink == 1))
    if os.name != 'nt':
        _require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
    return info


def identity(path, directory=False):
    """Include nested file identities: a write needn't change the root mtime."""
    info = _fs_entry(path, directory=directory)
    if info is None:
        return None
    digest = hashlib.sha256()

    def visit(item, entry, depth):
        _require(entry and entry.st_dev == info.st_dev and depth <= 64)
        is_dir = stat.S_ISDIR(entry.st_mode)
        _require(is_dir or entry.st_nlink == 1)
        digest.update(repr((depth, item.name if depth else '', entry.st_dev, entry.st_ino,
                            entry.st_size, entry.st_mtime_ns, entry.st_mode)).encode('utf-8', 'surrogatepass'))
        if is_dir:
            for child in sorted(item.iterdir()):
                subdir = stat.S_ISDIR(child.lstat().st_mode)
                visit(child, _fs_entry(child, directory=subdir), depth + 1)

    visit(path, info, 0)
    return digest.hexdigest()


@dataclass(frozen=True)
class Target:
    part: str
    dest: Path
    old: Path
    new: Path | None
    tree: bool

    def positions(self):
        return [identity(self.dest, self.tree), identity(self.old, self.tree),
                identity(self.new, self.tree) if self.new else None]


def _layout(cfg, config_path, parts, run):
    data = cfg.data_dir.absolute()
    config = Path(config_path).absolute() if config_path is not None else None
    roots, targets = {}, []
    if config:
        for path in [data / 'cache', data / 'exports', data / _MARKER, data / f'.{cfg.db_path.name}.lock',
                     *(data / (cfg.db_path.name + s) for s in _SUFFIXES)]:
            if config == path or config in path.parents or path in config.parents:
                raise BackupError('配置文件和恢复数据路径冲突')
    for part in parts:
        dest = config if part == 'settings' else cfg.db_path.absolute() if part == 'database' else data / part
        _require(dest is not None and '..' not in dest.parts)
        _check_parents(dest)
        root = dest.parent / f'.gaze-restore-{run}-{part}'
        roots[part] = root
        if part == 'database':
            for suffix in _SUFFIXES:
                name = dest.name + suffix
                targets.append(Target(part, dest.with_name(name), root / name,
                                      None if suffix else root / 'new', False))
        else:
            targets.append(Target(part, dest, root / 'old', root / 'new', part != 'settings'))
    return roots, targets


def _binding(targets):
    return hashlib.sha256(b'\0'.join(os.fsencode(os.path.normcase(t.dest)) for t in targets)).hexdigest()


def _root_id(root):
    _check_parents(root)
    info = _private(root, directory=True)
    return [info.st_dev, info.st_ino]


def _preflight(marker, roots, sizes, targets, originals):
    # The journal itself always lives on the data volume, even when only
    # settings are selected. Old trees and WAL files move by rename.
    volumes = {}

    def reserve(parent, amount):
        device = parent.stat().st_dev
        if device not in volumes:
            volumes[device] = shutil.disk_usage(parent).free - (4 << 20)
        volumes[device] -= amount
        if volumes[device] < 0:
            raise BackupError('恢复目标磁盘空间不足，请释放空间或减少恢复范围后重试')

    reserve(marker.parent, 0)
    for part, root in roots.items():
        root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        amount = sizes[part]
        if part == 'settings' and originals[-1]:
            amount += targets[-1].dest.stat().st_size
        reserve(root.parent, amount)


def _move(src, dst):
    os.replace(src, dst)
    manager._sync(dst.parent)
    manager._sync(src.parent)


def _record(marker, state, roots):
    # Bind the intent to every private root, including a config volume which
    # may have a different trust boundary. A copied or edited marker alone
    # cannot authorize undo of a previously completed restore.
    payload = json.dumps(state, sort_keys=True).encode('ascii')
    for root in roots.values():
        with (root / '.intent').open('xb') as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        manager._sync(root)
        manager._sync(root.parent)
    fd, temp = tempfile.mkstemp(prefix='.gaze-restore-', dir=marker.parent)
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        _require(not _fs_entry(marker))
        os.replace(temp, marker)
    finally:
        Path(temp).unlink(missing_ok=True)


def _undo(targets, rows):
    # Enumerate only valid pre-swap, mid-swap, post-swap or already undone
    # positions. Check ALL targets before moving even the first one back.
    actions = []
    _require(isinstance(rows, list) and len(rows) == len(targets))
    for target, row in zip(targets, rows):
        _require(isinstance(row, list) and len(row) == 3 and all(
            x is None or isinstance(x, str) and re.fullmatch('[a-f0-9]{64}', x) for x in row))
        original, saved, staged = row
        config = target.part == 'settings' and original is not None
        _require(bool(staged) == bool(target.new) and bool(saved) == config)
        current = target.positions()
        if current == row or config and current == [saved, None, None]:
            continue
        if config:
            _require(current == [staged, saved, None])
            actions.append((target, current, target.old, target.dest))
            continue
        if current == [staged, original, None] and staged:
            actions.append((target, current, target.dest, target.new))
            current = [None, original, staged]
        _require(current == [None, original, staged])
        if original:
            actions.append((target, current, target.old, target.dest))
    for target, expected, src, dst in actions:
        _require(target.positions() == expected)
        _move(src, dst)


def _cleanup(roots, ids, retained=()):
    # Never recursively delete old backups. A leftover after a cleanup error
    # is preferable to removing an unrecognized file or another run's data.
    for part, root in roots.items():
        try:
            if _root_id(root) != ids[part]:
                continue
            (root / '.intent').unlink(missing_ok=True)
            if part in retained:
                continue
            new = root / 'new'
            if part in ('cache', 'exports'):
                if _fs_entry(new, directory=True):
                    shutil.rmtree(new)
            else:
                for suffix in (_SUFFIXES if part == 'database' else ('',)):
                    path = root / ('new' + suffix)
                    if _fs_entry(path):
                        path.unlink()
            if part == 'settings' and _fs_entry(root / 'old'):
                (root / 'old').unlink()
            root.rmdir()
        except (OSError, BackupError, KeyError):
            continue


def recover(cfg, config_path):
    marker = cfg.db_path.absolute().parent / _MARKER
    try:
        if not _fs_entry(marker):
            return False
        _check_parents(marker)
        with manager._maintenance(cfg.db_path.absolute()):
            if not _fs_entry(marker):
                return False
            _require(_private(marker).st_size <= 8192)
            with marker.open('rb') as file:
                payload = file.read(8193)
                state = json.loads(payload, object_pairs_hook=_json_pairs)
            _require(isinstance(state, dict) and set(state) == {'run', 'roots', 'binding', 'rows'})
            run, ids = state['run'], state['roots']
            _require(isinstance(run, str) and re.fullmatch('[a-f0-9]{32}', run))
            _require(isinstance(ids, dict) and ids and ids.keys() <= set(PARTS))
            roots, targets = _layout(cfg, config_path, [p for p in PARTS if p in ids], run)
            _require(_binding(targets) == state['binding'])
            _require(all(_root_id(root) == ids[p] for p, root in roots.items()))
            for root in roots.values():
                intent = root / '.intent'
                _require(_fs_entry(intent) and intent.stat().st_size == len(payload))
                with intent.open('rb') as file:
                    _require(file.read(8193) == payload)
            _undo(targets, state['rows'])
            marker.unlink()
            manager._sync(marker.parent)
            _cleanup(roots, ids)
            return True
    except (OSError, ValueError, TypeError, RecursionError, BackupError, manager.MigrationError) as exc:
        raise BackupError(_ERROR) from exc


@contextmanager
def transaction(cfg, config_path, parts, sizes, progress):
    """Yield private roots for staging; publish on normal context exit."""
    run = uuid.uuid4().hex
    roots, targets = _layout(cfg, config_path, parts, run)
    marker = cfg.db_path.absolute().parent / _MARKER
    _check_parents(marker)
    marker.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with manager._maintenance(cfg.db_path.absolute()):
        _require(not _fs_entry(marker))
        if 'database' in parts:
            migrations = marker.parent / f'.{cfg.db_path.name}.migrations'
            if _fs_entry(migrations, directory=True) and _fs_entry(migrations / 'pending.json'):
                raise BackupError('数据库升级尚未完成，请先重启观己完成升级再恢复')
        originals = [identity(t.dest, t.tree) for t in targets]
        _preflight(marker, roots, sizes, targets, originals)
        ids = {}
        retained = {t.part: str(t.old.parent) for t, old in zip(targets, originals) if old}
        pending = False
        try:
            for part, root in roots.items():
                root.mkdir(mode=0o700)
                ids[part] = _root_id(root)
            if 'settings' in retained:
                # Config determines the data directory on startup: never let
                # its canonical path disappear, even between two renames.
                config = targets[-1]
                shutil.copyfile(config.dest, config.old)
                config.old.chmod(0o600)
                manager._sync(config.old)
            yield roots, retained
            rows = [t.positions() for t in targets]
            for t, row, old in zip(targets, rows, originals):
                _require(row[0] == old and bool(row[1]) == (t.part == 'settings' and bool(old))
                         and bool(row[2]) == bool(t.new))
            _require(all(_root_id(root) == ids[p] for p, root in roots.items()))
            state = dict(run=run, roots=ids, binding=_binding(targets), rows=rows)
            _record(marker, state, roots)
            pending = True
            manager._sync(marker.parent)
            for i, (t, row) in enumerate(zip(targets, rows)):
                if progress:
                    progress('restore_swap', i, len(targets))
                _require(_root_id(t.old.parent) == ids[t.part])
                _require(t.positions() == row)
                if row[0] and t.part != 'settings':
                    _move(t.dest, t.old)
                if t.new:
                    _require(identity(t.dest, t.tree) == (row[0] if t.part == 'settings' else None))
                    _move(t.new, t.dest)
            if progress:
                progress('restore_swap', len(targets), len(targets))
            for t, row in zip(targets, rows):
                _require(t.positions() == [row[2], row[1] or row[0], None])
            if 'database' in parts:
                _require(manager.validate_file(cfg.db_path.absolute()) == SCHEMA_VERSION)
            marker.unlink()  # commit point
        except BaseException:
            if pending:
                try:
                    _require(all(_root_id(root) == ids[p] for p, root in roots.items()))
                    _undo(targets, rows)
                    marker.unlink()
                    manager._sync(marker.parent)
                except (OSError, BackupError) as error:
                    raise BackupError(_ERROR) from error
            _cleanup(roots, ids)
            raise
        try:
            manager._sync(marker.parent)
        except OSError:
            raise BackupError('数据已切换，但无法确认落盘；请保留回滚副本并检查磁盘') from None
        _cleanup(roots, ids, retained)
