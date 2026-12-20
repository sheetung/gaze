"""Recognize only layouts actually shipped by Gaze, including legacy backups."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from functools import lru_cache
from pathlib import Path

from .legacy import V1, V2
from .schema import SCHEMA, SCHEMA_VERSION


class MigrationError(RuntimeError):
    """Only fixed, credential-free messages should reach the user."""


class UnsupportedVersion(MigrationError):
    pass


_INVALID = '数据库不是受支持的 Gaze schema'
_CATALOG = 'SELECT type,name,tbl_name,sql FROM sqlite_schema'


@lru_cache(maxsize=3)
def _layout(version):
    with closing(sqlite3.connect(':memory:')) as ref:
        ref.executescript({1: V1, 2: V2, 3: SCHEMA}[version])
        return frozenset(ref.execute(_CATALOG))


def identify(db: sqlite3.Connection) -> int:
    # Validate the definition of meta *before* reading the version. Do not run
    # a view, trigger or virtual table supplied in an uploaded SQLite file.
    current = _layout(SCHEMA_VERSION)
    entries = db.execute(_CATALOG).fetchmany(len(current) + 1)
    actual = {tuple(row) for row in entries}
    if len(entries) != len(actual) or len(entries) > len(current):
        raise MigrationError(_INVALID)
    if not any(row[0:2] == ('table', 'meta') and row in current for row in actual):
        raise MigrationError(_INVALID)
    row = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    if row is not None and row[0] not in ('1', '2', str(SCHEMA_VERSION)):
        raise UnsupportedVersion('数据库 schema 版本不受支持，请使用匹配或更新的观己版本')
    if actual == current:
        if row is None or row[0] != str(SCHEMA_VERSION):
            raise MigrationError(_INVALID)
        return SCHEMA_VERSION
    # Older installations may have gained chapters before the stamp changed.
    # Usage tracking and explicit performance indexes were added incrementally.
    for version in (1, 2):
        expected = _layout(version)
        required = {r for r in expected if r[0] == 'table' and r[1] != 'llm_usage'}
        if required <= actual <= expected and (row is None or int(row[0]) <= version):
            return int(row[0]) if row else version
    raise MigrationError(_INVALID)


def check_integrity(db: sqlite3.Connection) -> None:
    if db.execute('PRAGMA integrity_check(1)').fetchone()[0] != 'ok':
        raise MigrationError('数据库完整性检查失败')
    if db.execute('PRAGMA foreign_key_check').fetchone() is not None:
        raise MigrationError('数据库关联完整性检查失败')


def validate_file(path: Path) -> int:
    """Read only a closed, standalone snapshot. Never ignore an active WAL."""
    try:
        if any(path.with_name(path.name + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
            raise MigrationError('数据库快照不是独立文件')
        uri = path.absolute().as_uri() + '?mode=ro&immutable=1'
        with closing(sqlite3.connect(uri, uri=True)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            db.execute('PRAGMA query_only=ON')
            version = identify(db)
            check_integrity(db)
            return version
    except (OSError, sqlite3.Error, UnicodeError) as exc:
        raise MigrationError('数据库完整性检查失败') from exc
