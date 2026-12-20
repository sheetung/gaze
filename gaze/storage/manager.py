"""Automatic SQLite upgrade gate shared by Web, CLI, workers and backup restore.

Only a fully checked *offline* copy may replace the live database. No running
application should ever see a partly rebuilt schema or a missing main file.
"""
from __future__ import annotations

import filecmp
import json
import os
import re
import shutil
import sqlite3
import stat
import threading
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from pathlib import Path

from .schema import SCHEMA, SCHEMA_VERSION
from .steps import upgrade
from .validation import MigrationError, UnsupportedVersion, check_integrity, identify, validate_file

_LOCK = threading.RLock()
_SUFFIXES = ('-wal', '-shm', '-journal')
_SPACE_ERROR = '数据库升级空间不足，请释放数据目录所在磁盘的空间后重试，原数据未被替换'
_RECOVERY_ERROR = '数据库升级状态异常，已停止写入。请保留数据目录及迁移快照后检查'
_FAILED = '数据库升级未完成，请检查数据库、可用空间和目录权限后重试'


def _check_path(path: Path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    valid = stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode)
    if not valid or getattr(info, 'st_file_attributes', 0) & 0x400:
        raise MigrationError('数据库维护路径包含链接或特殊文件，已停止写入')
    return info


def _sync(path: Path):
    if path.is_dir():
        if os.name == 'nt':
            return  # Windows has no portable directory fsync.
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    else:
        with path.open('rb+') as stream:
            os.fsync(stream.fileno())


@contextmanager
def _maintenance(path: Path):
    """Serialize check-and-replace across processes; OS releases on crash."""
    lock = path.with_name('.' + path.name + '.lock')
    _check_path(lock)
    with _LOCK, lock.open('a+b') as handle:
        if os.name == 'nt':
            import msvcrt
            handle.seek(0)
            msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield


def _space(path, size, copies):
    if shutil.disk_usage(path.parent).free < size * copies + 4 * 1024 * 1024:
        raise MigrationError(_SPACE_ERROR)


def _connect(path):
    db = sqlite3.connect(path.as_uri() + '?mode=rw', uri=True, timeout=30, check_same_thread=False)
    try:
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA foreign_keys=ON')
    except BaseException:
        db.close()
        raise
    return db


def prepare_restore(path: Path) -> int:
    """Upgrade a private, disposable staging file, never the upload or live DB."""
    path = path.absolute()
    try:
        version = validate_file(path)
        if version == SCHEMA_VERSION:
            return version
        _space(path, path.stat().st_size, 3)
        with closing(_connect(path)) as db:
            db.execute('PRAGMA journal_mode=DELETE')
            db.execute('PRAGMA synchronous=FULL')
            upgrade(db, version)
            # Reclaim the temporary copies of old tables before publication.
            if db.execute('PRAGMA freelist_count').fetchone()[0]:
                db.execute('VACUUM')
        if validate_file(path) != SCHEMA_VERSION:
            raise MigrationError('数据库未升级到目标版本')
        _sync(path)
        return SCHEMA_VERSION
    except (OSError, sqlite3.Error, ValueError) as exc:
        raise MigrationError(_FAILED) from exc


def _standalone(path):
    if any(_check_path(path.with_name(path.name + s)) for s in _SUFFIXES):
        raise MigrationError('数据库仍有事务文件，请关闭其他观己进程后重试')


def _identity(path):
    info = _check_path(path)
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns] if info else None


def _checkpoint(path, snapshot, version):
    # No file copy of an open WAL database. Refuse to switch if another
    # connection prevents SQLite from obtaining exclusive ownership.
    with closing(_connect(path)) as source:
        source.execute('PRAGMA busy_timeout=2000')
        source.execute('PRAGMA locking_mode=EXCLUSIVE')
        if source.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
            raise MigrationError('数据库正在使用，请关闭其他进程后重试')
        source.execute('BEGIN EXCLUSIVE')
        source.commit()
        if identify(source) != version:
            raise MigrationError(_RECOVERY_ERROR)
        check_integrity(source)
        snapshot.touch(mode=0o600, exist_ok=False)
        with closing(_connect(snapshot)) as target:
            source.backup(target, pages=256)
    _standalone(path)
    if validate_file(snapshot) != version:
        raise MigrationError('迁移快照校验失败')
    _sync(snapshot)


def _write_state(root, state):
    temp = root / 'pending.tmp'
    if _check_path(temp):
        temp.unlink()
    with temp.open('x', encoding='ascii') as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    os.replace(temp, root / 'pending.json')
    _sync(root)


def _discard_target(target):
    # Only the private, generated working name and its SQLite sidecars.
    for suffix in ('', *_SUFFIXES):
        item = target.with_name(target.name + suffix)
        if _check_path(item):
            item.unlink()


def _finish(root, run, success):
    target = run / 'target.sqlite3'
    _discard_target(target)
    if success:
        _check_path(run / 'complete')
        (run / 'complete').touch(exist_ok=True)
        _sync(run)
    (root / 'pending.json').unlink()
    _sync(root)


def _rollback(path, run, state):
    # A failed post-switch check must not overwrite an unrelated replacement.
    _standalone(path)
    snapshot = run / 'source.sqlite3'
    if (_identity(path) not in (None, state['target']) or not _check_path(snapshot)
            or validate_file(snapshot) != state['version']):
        raise MigrationError(_RECOVERY_ERROR)
    target = run / 'target.sqlite3'
    _discard_target(target)
    shutil.copyfile(snapshot, target)
    os.chmod(target, 0o600)
    _sync(target)
    state['rollback'] = _identity(target)
    _write_state(run.parent, state)
    os.replace(target, path)
    _sync(path.parent)
    _finish(run.parent, run, False)


def _recover(path, root):
    marker = root / 'pending.json'
    info = _check_path(marker)
    if not info:
        return
    if info.st_size > 4096:
        raise MigrationError(_RECOVERY_ERROR)
    state = json.loads(marker.read_text(encoding='ascii'))
    if (not isinstance(state, dict) or not isinstance(state.get('run'), str)
            or not re.fullmatch(r'[a-f0-9]{32}', state['run']) or state.get('version') not in (1, 2)):
        raise MigrationError(_RECOVERY_ERROR)
    run = root / state['run']
    if not _check_path(run, directory=True):
        raise MigrationError(_RECOVERY_ERROR)
    active = _identity(path)
    if active and active in (state['source'], state.get('rollback')):
        # Crash before replacement: the original still owns the canonical path.
        _discard_target(run / 'target.sqlite3')
        # Keep the original verified snapshot for the retry, including on
        # repeated restarts with an unchanged database and low free space.
        return state
    if not state.get('target') or (active and active != state['target']):
        raise MigrationError(_RECOVERY_ERROR)
    if active:
        try:
            if validate_file(path) == SCHEMA_VERSION:
                _finish(root, run, True)
                return
        except UnsupportedVersion:
            raise
        except MigrationError:
            pass
    _rollback(path, run, state)


def _expire_snapshots(root):
    # Only completed upgrades are eligible. Keep the most recent indefinitely.
    done = []
    for run in root.iterdir():
        if not re.fullmatch(r'[a-f0-9]{32}', run.name) or not _check_path(run, directory=True):
            continue
        stamp = _check_path(run / 'complete')
        if stamp:
            done.append((stamp.st_mtime, run.name))
    for stamp, name in sorted(done, reverse=True)[1:]:
        if time.time() - stamp >= 7 * 86400:
            run = root / name
            if _check_path(run / 'source.sqlite3'):
                (run / 'source.sqlite3').unlink()
            (run / 'complete').unlink()
            run.rmdir()


def _migrate(path, root, version, size, retry=None):
    _space(path, size, 4 if retry else 5)
    root.mkdir(mode=0o700, exist_ok=True)
    _check_path(root, directory=True)
    run = root / (retry['run'] if retry else uuid.uuid4().hex)
    if not retry:
        run.mkdir(mode=0o700)
    snapshot, target = run / 'source.sqlite3', run / 'target.sqlite3'
    if retry:
        # Re-check the live source has not been changed by another program.
        _standalone(path)
        if (not _check_path(snapshot) or validate_file(snapshot) != version
                or _identity(path) not in (retry['source'], retry.get('rollback'))):
            raise MigrationError(_RECOVERY_ERROR)
        # A new backup uses the same SQLite header normalization. Do not
        # overwrite the retained source, even if the previous attempt failed.
        _checkpoint(path, target, version)
        if not filecmp.cmp(snapshot, target, shallow=False):
            raise MigrationError(_RECOVERY_ERROR)
    else:
        try:
            _checkpoint(path, snapshot, version)
        except BaseException:
            if not snapshot.exists():
                run.rmdir()
            raise
    _sync(run)
    _sync(path.parent)
    state = dict(run=run.name, version=version, source=_identity(path))
    _write_state(root, state)
    try:
        if not retry:
            shutil.copyfile(snapshot, target)
        prepare_restore(target)
        os.chmod(target, 0o600)
        state['target'] = _identity(target)
        _write_state(root, state)
        _standalone(path)
        if _identity(path) != state['source']:
            raise MigrationError(_RECOVERY_ERROR)
        os.replace(target, path)
    except Exception:
        if _identity(path) == state['source']:
            _discard_target(target)
        raise
    try:
        _sync(path.parent)
        if validate_file(path) != SCHEMA_VERSION:
            raise MigrationError(_RECOVERY_ERROR)
    except Exception:
        _rollback(path, run, state)
        raise
    _finish(root, run, True)


def _initialize(path):
    # Interrupted first starts must not leave a zero-byte canonical database.
    with tempfile.TemporaryDirectory(dir=path.parent, prefix='.gaze-init-') as folder:
        staged = Path(folder) / 'new.sqlite3'
        staged.touch(mode=0o600, exist_ok=False)
        with closing(_connect(staged)) as db:
            db.executescript('BEGIN IMMEDIATE;\n' + SCHEMA)
            db.execute("INSERT INTO meta(key,value) VALUES('schema_version',?)", (str(SCHEMA_VERSION),))
            db.commit()
        if _check_path(path) is not None:
            raise MigrationError(_RECOVERY_ERROR)
        os.replace(staged, path)
        _sync(path.parent)


def _activate(db):
    try:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('PRAGMA synchronous=NORMAL')
        return db
    except BaseException:
        db.close()
        raise


def open_database(path: Path) -> sqlite3.Connection:
    path = Path(path).absolute()
    root = path.with_name('.' + path.name + '.migrations')
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with _maintenance(path):
            retry = _recover(path, root) if _check_path(root, directory=True) else None
            info = _check_path(path)
            for suffix in _SUFFIXES:
                _check_path(path.with_name(path.name + suffix))
            if not info:
                _standalone(path)
                if root.exists() and any(root.iterdir()):
                    raise MigrationError(_RECOVERY_ERROR)
                _initialize(path)
            elif not info.st_size:
                raise MigrationError('已有数据库为空，请检查文件或恢复备份，已停止写入')
            else:
                db = _connect(path)
                try:
                    version = identify(db)
                    if version == SCHEMA_VERSION:
                        if retry:
                            raise MigrationError(_RECOVERY_ERROR)
                        if root.exists():
                            _prune_once(root)
                        return _activate(db)
                    size = db.execute('PRAGMA page_size').fetchone()[0] * db.execute('PRAGMA page_count').fetchone()[0]
                except BaseException:
                    db.close()
                    raise
                db.close()
                _migrate(path, root, version, size, retry)
            return _activate(_connect(path))
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError) as exc:
        raise MigrationError(_FAILED) from exc


_last_prune = {}


def _prune_once(root):
    now = time.monotonic()
    if now - _last_prune.get(root, -86400) >= 86400:
        _last_prune[root] = now
        try:
            _expire_snapshots(root)
        except (OSError, MigrationError):
            pass  # Retention failure must not invalidate a successful upgrade.
