"""Local UID ownership, race, and rollback checks. Never contact a real service."""
import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Barrier
from unittest.mock import AsyncMock

import httpx
import pytest

from gaze import account_owner as owners
from gaze.config import _ENV_OVERRIDES, load_config
from gaze.fetch.bilibili import API_HISTORY_CURSOR, API_NAV, BilibiliClient, BilibiliError, ScriptedBilibiliClient
from gaze.progress import safe_error
from gaze.service import DigestService
from gaze.store import Store, WatchEvent

DAY = '2023-11-14'
EVENT = WatchEvent('BV0000000000', 0, 'offline', '', None, '', 30, 30, 1700000000, DAY)
ROW = {'history': {'bvid': EVENT.bvid, 'business': 'archive'}, 'title': 'offline', 'view_at': EVENT.view_at}


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    for key in _ENV_OVERRIDES:
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / 'isolated.toml'
    path.write_text('[general]\ntimezone="UTC"\ndata_dir="local"\n', encoding='utf8')
    config = load_config(path)
    config.ensure_dirs()
    config.bilibili.sessdata = 'offline-fixture'
    config.bilibili.request_interval = config.bilibili.request_jitter = 0
    config.bilibili.max_retries = 1
    config.bilibili.risk_policy = 'stop'
    return config


@pytest.fixture
def store(cfg):
    with Store(cfg.db_path) as db:
        yield db


def sync(cfg, store, calls, *, uid=17, logged=True, before_write=None, result=0):
    def handler(request):
        calls.append(request.url.path)
        if calls[-1] == httpx.URL(API_NAV).path:
            return httpx.Response(200, json={'code': 0, 'data': {'isLogin': logged, 'mid': uid}})
        assert calls[-1] == httpx.URL(API_HISTORY_CURSOR).path
        if before_write:
            before_write()
        return httpx.Response(200, json={'code': result, 'data': {'list': [ROW]}})

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler), trust_env=False) as http:
            client = BilibiliClient(cfg.bilibili, client=http)
            client._get_mixin_key = AsyncMock(return_value='0'*32)
            svc = DigestService(cfg, store=store, bili=client, llm=object())
            return await svc.ingest(DAY, max_pages=1)
    return asyncio.run(run())


@pytest.mark.parametrize('uid', [True, False, None, 0, -1, 1.0, 2**63, '004', '+4', '１２', '4\n', '9'*5000])
def test_bad_uid_never_claims_store(store, uid):
    with pytest.raises(owners.AccountError):
        owners.bind(store, uid, allow_legacy=True)
    with pytest.raises(owners.AccountError):
        owners.parse_uid(uid)
    assert owners.owner(store) is None


@pytest.mark.parametrize('raw', [None, '', 'foo', ' 1', '00', '9223372036854775808', b'123'])
def test_malformed_marker_is_not_unbound(store, cfg, raw):
    with store._cursor() as cur:
        cur.execute('INSERT INTO meta(key,value) VALUES(?,?)', (owners.KEY, raw))
    calls = []
    with pytest.raises(owners.AccountError):
        sync(cfg, store, calls)
    assert not calls
    with pytest.raises(owners.AccountError):
        owners.bind(store, 17, allow_legacy=True)
    assert store._conn.execute('SELECT value FROM meta WHERE key=?', (owners.KEY,)).fetchone()[0] == raw


def test_legacy_history_needs_explicit_confirmation(cfg, store):
    store.upsert_events([EVENT])
    cfg.bilibili.account_uid = '17'
    calls = []
    with pytest.raises(owners.AccountError, match='核对原账号'):
        sync(cfg, store, calls)
    assert calls == [] and owners.owner(store) is None
    with pytest.raises(owners.AccountError):
        owners.bind(store, 17, allow_legacy=1)
    owners.bind(store, 17, allow_legacy=True)
    owners.bind(store, 17)
    assert sync(cfg, store, calls) == 1
    assert len(store.events_for_date(DAY)) == 1
    with pytest.raises(owners.AccountError):
        owners.bind(store, 18, allow_legacy=True)
    with pytest.raises(owners.AccountError):
        store.set_meta(owners.KEY, '18')
    with pytest.raises(owners.AccountError):
        store.upsert_events([EVENT])
    with sqlite3.connect(cfg.db_path.as_uri() + '?mode=ro', uri=True) as conn:
        assert owners.owner(conn) == 17 and owners.has_history(conn)
    conn.close()


def test_existing_daily_digest_alone_requires_confirmation(store):
    store.save_daily_digest(DAY, {'overview_md':'offline report'})
    assert owners.has_history(store)
    with pytest.raises(owners.AccountError):
        owners.bind(store, 17)


def test_empty_first_sync_checks_login_and_persists(cfg, store):
    calls = []
    assert sync(cfg, store, calls, uid='17') == 1
    assert calls == [httpx.URL(API_NAV).path, httpx.URL(API_HISTORY_CURSOR).path]
    with Store(cfg.db_path) as reopened:
        assert owners.owner(reopened) == 17
        assert len(reopened.events_for_date(DAY)) == 1
        with pytest.raises(owners.AccountError) as err:
            sync(cfg, reopened, calls, uid=987654)
        assert len(calls) == 3 and owners.owner(reopened) == 17
        assert safe_error(err.value) == str(err.value)
        assert '987654' not in safe_error(err.value) and 'offline-fixture' not in safe_error(err.value)


def test_configuration_conflicts_before_history(cfg, store):
    cfg.bilibili.account_uid = '18'
    calls = []
    with pytest.raises(owners.AccountError, match='不一致'):
        sync(cfg, store, calls, uid=17)
    assert len(calls) == 1 and owners.owner(store) is None
    owners.bind(store, 17)
    with pytest.raises(owners.AccountError, match='不一致'):
        sync(cfg, store, calls, uid=18)
    assert len(calls) == 1 and not owners.has_history(store)


@pytest.mark.parametrize('logged,uid', [(False,17),(True,0),(True,None),(True,True),(True,'17.0')])
def test_invalid_login_blocks_history(cfg, store, logged, uid):
    calls = []
    with pytest.raises(owners.AccountError):
        sync(cfg, store, calls, uid=uid, logged=logged)
    assert len(calls) == 1 and owners.owner(store) is None


def test_missing_login_makes_no_requests(cfg, store):
    calls = []
    cfg.bilibili.sessdata = ''
    with pytest.raises(owners.AccountError, match='未配置'):
        sync(cfg, store, calls)
    assert not calls and not owners.has_history(store)


def test_injected_client_must_match_active_config(cfg, store):
    client = BilibiliClient(replace(cfg.bilibili, account_uid='22'))
    client.check_login = AsyncMock()
    service = DigestService(cfg, store=store, bili=client, llm=object())
    with pytest.raises(owners.AccountError, match='变化'):
        asyncio.run(service.ingest(DAY))
    client.check_login.assert_not_awaited()


def test_new_history_during_lookup_requires_manual_review(cfg, store):
    with Store(cfg.db_path) as another:
        with pytest.raises(owners.AccountError, match='核对原账号'):
            sync(cfg, store, [], before_write=lambda: another.upsert_events([EVENT]))
    assert owners.owner(store) is None
    assert store.events_for_date(DAY)[0].raw is None


def test_history_failure_does_not_claim_database(cfg, store):
    with pytest.raises(BilibiliError):
        sync(cfg, store, [], result=-101)
    assert owners.owner(store) is None and not owners.has_history(store)


@pytest.mark.parametrize('field', ['account_uid','sessdata'])
def test_changed_config_during_request(cfg, store, field):
    with pytest.raises(owners.AccountError, match='变化'):
        sync(cfg, store, [], before_write=lambda: setattr(cfg.bilibili, field, '18'))
    assert owners.owner(store) is None and not owners.has_history(store)


def test_competing_login_before_write(cfg, store):
    with Store(cfg.db_path) as another:
        with pytest.raises(owners.AccountError, match='不一致'):
            sync(cfg, store, [], before_write=lambda: owners.bind(another, 18))
    assert owners.owner(store) == 18 and not owners.has_history(store)


def test_failed_first_insert_rolls_back_all(store):
    with pytest.raises(AttributeError):
        store.upsert_events([EVENT, None], owner_uid=17)
    assert owners.owner(store) is None and not owners.has_history(store)
    assert not store._conn.execute('SELECT 1 FROM media_items').fetchone()


def test_simultaneous_first_binding(cfg, store):
    barrier = Barrier(2)
    def attempt(db, uid):
        barrier.wait(5)
        try:
            owners.bind(db, uid)
        except owners.AccountError:
            return None
        return uid
    with Store(cfg.db_path) as other, ThreadPoolExecutor(2) as pool:
        tasks = [pool.submit(attempt, db, uid) for db,uid in [(store,17),(other,18)]]
        results = [t.result(timeout=8) for t in tasks]
    assert results.count(None)==1 and owners.owner(store) in results


def test_scripted_client_cannot_touch_owned_history(cfg, store):
    owners.bind(store, 17)
    scripted = ScriptedBilibiliClient(cfg.bilibili, {'history':[ROW]})
    svc = DigestService(cfg,store=store,bili=scripted,llm=object())
    with pytest.raises(owners.AccountError):
        asyncio.run(svc.ingest(DAY))
    assert not owners.has_history(store)
