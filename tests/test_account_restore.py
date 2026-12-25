"""Panel backup/restore must not silently switch identities or carry login secrets."""
import json
import sqlite3

import pytest

from gaze import account_owner, backup, backup_stream
from gaze.storage import legacy
from gaze.store import Store
from gaze.web import app
from test_backup import cfg_at
from test_web_backup_api import Fake, _create, _preview, _restore, cfg


def _import(blob, parts, password=''):
    preview = _preview(blob, password)
    assert preview.response[0] == 200, preview.response[1]
    return _restore({'token':preview.response[1]['token'], 'parts':parts}).response


@pytest.mark.parametrize('direct', [True, False])
def test_web_encrypted_export_excludes_login_even_with_credentials(cfg, tmp_path, direct):
    with cfg.open('a', encoding='utf8') as file:
        file.write('[bilibili]\nsessdata="demo-login"\nbili_jct="demo-csrf"\n'
                   'buvid3="demo-device"\naccount_uid="123"\nrefresh_token="demo-refresh"\n'
                   'request_interval=2.5\n[llm]\napi_key="mock-model-token"\n')
    body = {'scope':'settings','password':'local-fixture','credentials':True}
    if direct:
        response = _create(body)
    else:
        prepared = Fake('POST','/api/backup/prepare',body).run().response
        assert prepared[0] == 200
        response = Fake('GET','/api/backup/download?token='+prepared[1]['token']).run()
    assert response.response[0] == 200
    path, work = tmp_path/'from-panel', tmp_path/'unpack'
    path.write_bytes(response.wfile.getvalue())
    work.mkdir()
    manifest, checked = backup_stream.inspect_file(path, work, body['password'])
    settings = json.loads(checked.files['settings.json'])['settings']
    assert manifest['credentials'] and settings['llm']['api_key'] == 'mock-model-token'
    assert settings['bilibili'] == {'request_interval':2.5}


@pytest.mark.parametrize('local', [True,False])
def test_legacy_encrypted_login_never_imported_by_panel(cfg,local):
    if local:
        with cfg.open('a', encoding='utf8') as file:
            file.write('[bilibili]\nsessdata="demo-local"\nbili_jct="demo-local-csrf"\n'
                       'buvid3="demo-local-device"\naccount_uid="123"\nrefresh_token="demo-refresh"\n')
    original=app._read_raw_config().get('bilibili',{})
    password = 'temporary-passphrase'
    raw={'bilibili':dict(sessdata='archived-login',bili_jct='archived-csrf',buvid3='archived-device',timeout=6)}
    archive=backup.create(app._load_cfg(),raw,'settings',True,password)
    assert backup.inspect(archive,password)[0]['credentials']
    assert _import(archive,['settings'],password)[0]==200
    assert app._read_raw_config()['bilibili']==original|{'timeout':6}


def _source(tmp_path, uid=None):
    source=cfg_at(tmp_path/'source')
    source.ensure_dirs()
    with Store(source.db_path) as store:
        if uid is not None:
            account_owner.bind(store,uid)
        store.set_meta('marker','source')
    return backup.create(source,{'general':{'timezone':'Asia/Shanghai'}},'all')


@pytest.mark.parametrize('uid',[None,456])
def test_bound_database_rejects_unbound_or_other_owner_before_any_swap(cfg,tmp_path,uid):
    target=app._load_cfg()
    with Store(target.db_path) as store:
        account_owner.bind(store,123,allow_legacy=True)
    old=cfg.read_bytes()
    target.cache_dir.mkdir(exist_ok=True)
    (target.cache_dir/'marker').write_bytes(b'kept')
    code,body=_import(_source(tmp_path,uid),['data','settings'])
    assert code==400 and '账号' in body['error'] and '123' not in str(body) and '456' not in str(body)
    assert cfg.read_bytes()==old and (target.cache_dir/'marker').read_bytes()==b'kept'
    with Store(target.db_path) as store:
        assert account_owner.owner(store)==123 and account_owner.has_history(store)
    assert not list(target.data_dir.glob('.gaze-restore-*'))


def test_binding_after_preview_rechecked_at_apply(cfg):
    blob=_create({'scope':'database'}).wfile.getvalue()
    token=_preview(blob).response[1]['token']
    with Store(app._load_cfg().db_path) as store:
        account_owner.bind(store,123,allow_legacy=True)
    assert _restore({'token':token,'parts':['database']}).response[0]==400


def test_same_owner_allowed_and_missing_local_owner_not_trusted(cfg,tmp_path):
    archive=_source(tmp_path,123)
    assert _import(archive,['database'])[0]==400
    with Store(app._load_cfg().db_path) as store:
        account_owner.bind(store,123,allow_legacy=True)
    assert _import(archive,['database'])[0]==200
    with Store(app._load_cfg().db_path) as store:
        assert account_owner.owner(store)==123 and store.get_meta('marker')=='source'


def test_unknown_history_only_identical_roundtrip(cfg):
    target=app._load_cfg()
    blob=_create({'scope':'database'}).wfile.getvalue()
    assert _import(blob,['database'])[0]==200
    with sqlite3.connect(target.db_path) as db:
        db.execute("UPDATE media_items SET external_id='different'")
    db.close()
    assert _import(blob,['database'])[0]==400


@pytest.mark.parametrize('account',[None,'legacy','different','invalid'])
def test_empty_database_respects_verified_local_account(cfg,tmp_path,account):
    target=app._load_cfg()
    with sqlite3.connect(target.db_path) as db:
        db.execute('DELETE FROM watch_events')
    db.close()
    if account:
        with cfg.open('a',encoding='utf8') as file:
            file.write('[bilibili]\nsessdata="demo-local"\n')
            if account!='legacy':
                file.write('account_uid="'+('456' if account=='different' else '01')+'"\n')
    code,_=_import(_source(tmp_path,123),['database'])
    assert code==(400 if account else 200)


def test_legacy_restore_to_empty_target_stays_unbound(cfg,tmp_path):
    target=app._load_cfg()
    with sqlite3.connect(target.db_path) as db:
        db.execute('DELETE FROM watch_events')
    db.close()
    source=cfg_at(tmp_path/'legacy')
    source.ensure_dirs()
    with sqlite3.connect(source.db_path) as db:
        db.executescript(legacy.V1)
        db.execute("INSERT INTO watch_events(bvid,local_date) VALUES ('BV0000000001','2000-01-01')")
    db.close()
    before=source.db_path.read_bytes()
    blob=backup.create(source,{},'database')
    assert _import(blob,['database'])[0]==200
    assert before==source.db_path.read_bytes()
    with Store(target.db_path) as store:
        assert account_owner.has_history(store) and account_owner.owner(store) is None
        with pytest.raises(account_owner.AccountError):
            account_owner.check(store,123)


def test_invalid_archived_owner_rejected_without_mutating_live_database(cfg,tmp_path):
    source=cfg_at(tmp_path/'invalid')
    source.ensure_dirs()
    with Store(source.db_path):
        pass
    with sqlite3.connect(source.db_path) as db:
        db.execute("INSERT INTO meta(key,value) VALUES ('bilibili_owner_uid','001')")
    db.close()
    code,result=_import(backup.create(source,{},'database'),['database'])
    assert code==400 and '归属' in result['error']
    assert '001' not in str(result)


def test_nonempty_wal_owner_is_not_ignored(cfg,tmp_path):
    target=app._load_cfg()
    archive=_source(tmp_path,456)
    with Store(target.db_path) as store:
        store._conn.execute('PRAGMA wal_checkpoint(TRUNCATE)')
        account_owner.bind(store,123,allow_legacy=True)
        assert target.db_path.with_name(target.db_path.name+'-wal').stat().st_size>0
        code,body=_import(archive,['database'])
        assert code==400 and '其他 B 站账号' in body['error']
        assert account_owner.owner(store)==123


def test_empty_uid_not_treated_as_bad_config(cfg,tmp_path):
    with cfg.open('a',encoding='utf8') as file:
        file.write('[bilibili]\naccount_uid=""\n')
    assert _import(_create({'scope':'database'}).wfile.getvalue(),['database'])[0]==200


def test_conflicting_local_binding_rejects_same_uid_archive(cfg,tmp_path):
    with cfg.open('a',encoding='utf8') as file:
        file.write('[bilibili]\naccount_uid="456"\n')
    with Store(app._load_cfg().db_path) as store:
        account_owner.bind(store,123,allow_legacy=True)
    code,body=_import(_source(tmp_path,123),['database'])
    assert code==400 and '不一致' in body['error']
