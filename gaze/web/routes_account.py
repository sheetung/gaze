"""Panel-only account confirmation. No login material is returned to the browser."""
from __future__ import annotations

import asyncio
import hashlib
import os
import secrets
import tempfile
import threading
import time
from dataclasses import dataclass

from . import app as _app
from .. import account_owner as owners
from ..storage.restore_guard import storage_session


@dataclass(repr=False)
class _Attempt:
    actor: str
    method: str
    snapshot: tuple
    deadline: float
    key: str = ''
    candidate: object = None
    last_poll: float = 0
    busy: bool = False
    timer: threading.Timer | None = None


_lock = threading.Lock()
_pending = {}
_start_lock = threading.Lock()


def _discard(token):
    with _lock:
        entry = _pending.pop(token, None)
        if entry and entry.timer:
            entry.timer.cancel()


def _clear():
    with _lock:
        for item in _pending.values():
            item.timer.cancel()
        _pending.clear()


def _snapshot(cfg):
    with _app.Store(cfg.db_path) as store:
        uid = owners.owner(store)
        legacy = uid is None and owners.has_history(store)
    configured = cfg.bilibili.account_uid
    if configured:
        expected = owners.parse_uid(configured)
        if uid and uid != expected:
            raise owners.AccountError('mismatch')
        uid = expected
    info = cfg.db_path.stat()
    stamp = hashlib.sha256(cfg.bilibili.cookie_header().encode()).digest()
    return (cfg.db_path, info.st_dev, info.st_ino, stamp, uid, legacy)


def _managed():
    return any(os.environ.get(k) for k in ('BILI_SESSDATA', 'BILI_JCT', 'BILI_BUVID3'))


def _stage(raw):
    # Unlike ordinary setting updates, never truncate a bind-mounted config in place.
    path = _app._config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    text = _app.dump_toml(raw, header=_app._CONFIG_HEADER)
    fd, tmp = tempfile.mkstemp(prefix='.gaze-account-', dir=path.parent)
    try:
        with os.fdopen(fd, 'w', encoding='utf8') as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        return _app.Path(tmp)
    except BaseException:
        _app.Path(tmp).unlink(missing_ok=True)
        raise


def _commit(cfg, snapshot, candidate, method):
    from ..fetch.account import LoginError
    path = _app._config_path()
    raw = _app._read_raw_config()
    section = raw.setdefault('bilibili', {})
    if method != 'current':
        for field in ('sessdata', 'bili_jct', 'buvid3', 'refresh_token'):
            section.pop(field, None)
        if candidate:
            section.update(sessdata=candidate.session.sessdata, bili_jct=candidate.session.bili_jct,
                           buvid3=candidate.session.buvid3)
    if candidate:
        section['account_uid'] = str(candidate.uid)
    elif snapshot[4]:
        section['account_uid'] = str(snapshot[4])
    # A failed replace must not claim an unbound library. If interrupted after
    # replace but before commit, the legacy guard still prevents implicit writes.
    staged = None if method == 'current' and _managed() else _stage(raw)
    try:
        if _snapshot(_app._load_cfg()) != snapshot:
            raise LoginError('changed')
        if candidate:
            with _app.Store(cfg.db_path) as store, store._cursor() as cur:
                cur.execute('BEGIN IMMEDIATE')
                owners._bind_in_transaction(cur, candidate.uid, allow_legacy=snapshot[5])
                if staged:
                    os.replace(staged, path)
        elif staged:
            os.replace(staged, path)
    finally:
        if staged:
            staged.unlink(missing_ok=True)
    _clear()


class AccountRoutes:
    def _account_request(self, action, body):
        from ..fetch import account as provider
        from ..backup import BackupError
        admin = self._backup_admin() and (self.gateway_mode or _app._panel_auth_required())
        if not admin:
            if action == 'status':
                return self._json(dict(ok=True,admin=False,managed=False,configured=False,
                                       owner_uid='',legacy=False,qr_available=False))
            return self._error('请使用飞牛管理员账号或先启用面板登录口令',403)
        actor = self._backup_actor()
        if not self.gateway_mode:
            proof = self.headers.get('Authorization') or next((part.strip() for part in
                    self.headers.get('Cookie','').split(';') if part.strip().startswith(_app.SESSION_COOKIE+'=')), '')
            actor += ':' + hashlib.sha256(proof.encode()).hexdigest()
        try:
            cfg = _app._load_cfg()
            if action == 'status':
                _, _, _, _, uid, legacy = _snapshot(cfg)
                return self._json(dict(ok=True,admin=True,managed=_managed(),configured=cfg.bilibili.has_login,
                                       owner_uid=str(uid or ''),legacy=legacy,qr_available=provider.qr_available()))
            if action == 'cancel':
                token = body.get('token')
                with _lock:
                    item = _pending.get(token) if isinstance(token,str) else None
                    if item and item.actor == actor:
                        _pending.pop(token)
                        item.timer.cancel()
                return self._json({'ok': True})
            if action in ('confirm','logout'):
                if _app.STATE.running:
                    return self._error('任务运行中，请结束后再修改登录',409)
                with storage_session(cfg.data_dir):
                    if action == 'logout':
                        if body or _managed():
                            raise provider.LoginError('managed')
                        _commit(cfg, _snapshot(cfg), None, 'logout')
                    else:
                        self._confirm_account(actor, body, cfg, provider)
                return self._json({'ok':True})
            if action == 'start':
                result = self._account_start(actor, body, cfg, provider)
            else:
                result = self._account_poll(actor, body, cfg, provider)
            self._json(result)
        except (provider.LoginError,owners.AccountError) as exc:
            self._error(str(exc),400)
        except (OSError,BackupError,_app.ConfigError,_app.sqlite3.Error):
            self._error('本地配置或数据库暂不可用，请检查目录写入权限和挂载方式',503)
        except Exception:
            self._error('暂时无法核对账号，未更换登录，请稍后重试',503)

    def _account_start(self, actor, body, cfg, provider):
        method = body.get('method')
        if method not in ('current','manual','qr') or set(body)-{'method','sessdata','bili_jct'}:
            raise provider.LoginError('invalid')
        if _managed() and method!='current':
            raise provider.LoginError('managed')
        if not _start_lock.acquire(blocking=False):
            raise provider.LoginError('busy')
        try:
            snapshot = _snapshot(cfg)
            with _lock:
                if _pending and any(old.actor != actor for old in _pending.values()):
                    raise provider.LoginError('busy')
            _clear()
            entry = _Attempt(actor,method,snapshot,time.monotonic()+150)
            token = secrets.token_urlsafe(32)
            if method=='qr':
                entry.key, svg = provider.start_qr()
                payload = dict(state='waiting',qr_svg=svg)
            else:
                session = cfg.bilibili if method=='current' else provider.manual(cfg.bilibili,body)
                payload = _check_candidate(entry, cfg, session, provider)
            remaining = int(entry.deadline-time.monotonic())
            if remaining < 1:
                raise provider.LoginError('expired')
            entry.timer = threading.Timer(remaining, _discard, args=(token,))
            entry.timer.daemon = True
            with _lock:
                _pending[token] = entry
            try:
                entry.timer.start()
            except RuntimeError:
                _discard(token)
                raise
            return dict(ok=True,token=token,expires_in=remaining,**payload)
        finally:
            _start_lock.release()

    def _account_poll(self, actor, body, cfg, provider):
        token = body.get('token')
        with _lock:
            entry = _pending.get(token) if isinstance(token,str) else None
            now = time.monotonic()
            if not entry or entry.actor!=actor or entry.deadline<=now or not entry.key:
                raise provider.LoginError('expired')
            if entry.busy or (entry.last_poll and now-entry.last_poll<2.5):
                return dict(ok=True,state='waiting')
            entry.last_poll=now
            entry.busy=True
        try:
            state, session = provider.poll_qr(entry.key,cfg.bilibili)
            with _lock:
                if _pending.get(token) is not entry or entry.deadline<=time.monotonic():
                    raise provider.LoginError('expired')
            payload = _check_candidate(entry,cfg,session,provider) if session else dict(state=state)
            with _lock:
                if _pending.get(token) is not entry or entry.deadline<=time.monotonic():
                    raise provider.LoginError('expired')
                if session:
                    entry.key=''
                entry.busy=False
            return dict(ok=True,token=token,**payload)
        except BaseException:
            _discard(token)
            raise

    def _confirm_account(self, actor, body, cfg, provider):
        token=body.get('token')
        with _lock:
            entry=_pending.get(token) if isinstance(token,str) else None
            if not entry or entry.actor!=actor or entry.busy or not entry.candidate or entry.deadline<=time.monotonic():
                raise provider.LoginError('expired')
            if body.get('uid')!=str(entry.candidate.uid):
                raise owners.AccountError('mismatch')
            _pending.pop(token)
            entry.timer.cancel()
        if entry.method!='current' and _managed():
            raise provider.LoginError('managed')
        if entry.snapshot!=_snapshot(cfg):
            raise provider.LoginError('changed')
        _commit(cfg,entry.snapshot,entry.candidate,entry.method)


def _check_candidate(entry,cfg,session,provider):
    if entry.snapshot != _snapshot(cfg):
        raise provider.LoginError('changed')
    previous = entry.snapshot[4]
    if not previous and cfg.bilibili.has_login and entry.method!='current':
        previous = asyncio.run(provider.previous_uid(cfg.bilibili))
    candidate = asyncio.run(provider.verify(session, previous))
    entry.candidate = candidate
    # A verified existing session supplies an independent reference for replacement.
    # It cannot prove who created the old records, so still require explicit approval.
    legacy=entry.snapshot[5]
    need_uid=legacy and entry.method!='current' and previous is None
    return dict(state='confirm',uid=str(candidate.uid),name=candidate.name,legacy=legacy,require_uid=need_uid)
