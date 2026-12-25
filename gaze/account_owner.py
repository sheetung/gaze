"""One confirmed Bilibili viewer per history database. No credentials in SQLite."""
from __future__ import annotations

import re
import sqlite3
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .store import Store


KEY = 'bilibili_owner_uid'
_MESSAGES = {
    'invalid': '无法确认 B 站账号身份，请在「设置 → 基础配置」核对账号。',
    'legacy': '本库已有未绑定账号的历史，请先在「设置 → 基础配置」核对原账号后再同步。',
    'mismatch': 'B 站账号与历史归属不一致，已停止同步。请使用原账号或独立的数据目录。',
    'missing': '未配置 B 站登录信息，请先在「设置 → 基础配置」登录，或配置 BILI_SESSDATA。',
    'expired': 'B 站登录已失效，请在「设置 → 基础配置」重新登录。',
    'changed': '同步期间 B 站配置已变化，未写入本次记录，请重新开始。',
}


class AccountError(RuntimeError):
    def __init__(self, reason='invalid'):
        self.reason = reason if reason in _MESSAGES else 'invalid'
        self.safe_message = _MESSAGES[self.reason]
        self.auth_failed = self.reason == 'expired'
        super().__init__(self.safe_message)


def parse_uid(value: str | int) -> int:
    """Bilibili's numeric UID or its canonical decimal representation; never bool."""
    if type(value) is str and re.fullmatch('[1-9][0-9]{0,18}', value):
        value = int(value)
    if type(value) is not int or not 0 < value < 2**63:
        raise AccountError()
    return value


def _owner(db):
    row = db.execute('SELECT value FROM meta WHERE key=?', (KEY,)).fetchone()
    return None if row is None else parse_uid(row[0])


def owner(store: Store | sqlite3.Connection) -> int | None:
    if isinstance(store, sqlite3.Connection):
        return _owner(store)
    with store._lock:
        return _owner(store._conn)


def _history(db):
    return any(db.execute(sql).fetchone() is not None for sql in (
        'SELECT 1 FROM watch_events LIMIT 1', 'SELECT 1 FROM daily_digests LIMIT 1',
    ))


def has_history(store: Store | sqlite3.Connection) -> bool:
    if isinstance(store, sqlite3.Connection):
        return _history(store)
    with store._lock:
        return _history(store._conn)


def check(store: Store, uid: int | None = None) -> None:
    """Read-only preflight; repeat the authoritative comparison under the write lock."""
    current = owner(store)
    if current is None and has_history(store):
        raise AccountError('legacy')
    if uid is not None and current is not None and parse_uid(uid) != current:
        raise AccountError('mismatch')


def _bind_in_transaction(cur: sqlite3.Cursor, uid: int, *, allow_legacy=False) -> None:
    if type(uid) is not int:
        raise AccountError()
    uid = parse_uid(uid)
    current = _owner(cur)
    if current is not None:
        if current != uid:
            raise AccountError('mismatch')
        return
    if allow_legacy is not True and _history(cur):
        raise AccountError('legacy')
    cur.execute('INSERT INTO meta(key,value) VALUES (?,?)', (KEY, str(uid)))


def bind(store: Store, uid: int, *, allow_legacy=False) -> None:
    """Bind once. Explicit legacy approval never overrides an existing owner."""
    with store._cursor() as cur:
        cur.execute('BEGIN IMMEDIATE')
        _bind_in_transaction(cur, uid, allow_legacy=allow_legacy)
