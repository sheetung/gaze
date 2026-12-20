"""Portable backup format, trust boundary, and rollback tests (no web server)."""

import io
import json
import os
import sqlite3
import stat
import tomllib
import zipfile
from contextlib import closing
from pathlib import Path

import pytest

from gaze import backup
from gaze.config import _ENV_OVERRIDES, load_config
from gaze.storage import legacy, manager
from gaze.storage.schema import SCHEMA_VERSION
from gaze.storage.validation import MigrationError
from gaze.store import Store


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    for name in (*_ENV_OVERRIDES, 'OPENAI_API_KEY', 'GAZE_CONFIG_PATH'):
        monkeypatch.delenv(name, raising=False)


def cfg_at(path):
    path.mkdir(parents=True, exist_ok=True)
    config = path / 'config.toml'
    config.write_text('[general]\ndata_dir="./data"\ntimezone="UTC"\n', encoding='utf-8')
    return load_config(config)


def zip_items(blob):
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def pack(items):
    out = io.BytesIO()
    with zipfile.ZipFile(out, 'w', zipfile.ZIP_DEFLATED) as archive:
        for name, data in items:
            archive.writestr(name, data)
    return out.getvalue()


def test_restore_all_and_partial(tmp_path):
    src, dest = cfg_at(tmp_path / 'source'), cfg_at(tmp_path / 'dest')
    src.ensure_dirs()
    with Store(src.db_path) as store:
        store.add_vocab_term('domain', 'books', 'books')
        assert Path(str(src.db_path) + '-wal').is_file()
        (src.cache_dir / 'a').mkdir()
        (src.cache_dir / 'a' / 'b').write_bytes(b'cache')
        (src.export_dir / 'report.md').write_text('report')
        raw = {'general': {'data_dir': '/unportable', 'timezone': 'Asia/Shanghai'},
               'web': {'auth_hash': 'private', 'port': 9999},
               'unknown': {'private': True}, 'llm': {'api_key': 'source-key', 'api_key_env': 'ENV'}}
        blob = backup.create(src, raw, 'all', False, '')
    manifest, checked = backup.inspect(blob, '')
    assert manifest['scope'] == 'all' and not manifest['credentials']
    assert manifest['database']['schema_version'] == SCHEMA_VERSION
    meta = json.loads(checked.files['settings.json'])
    assert meta['settings'] == {'general': {'timezone': 'Asia/Shanghai'}, 'llm': {}}
    current = {'web': {'auth_hash': 'preserve'}, 'llm': {'api_key': 'existing'}}
    config = tmp_path / 'dest' / 'config.toml'
    before = config.read_bytes()
    result = backup.restore(checked, dest, current, config, ['data'])
    assert result.need_reopen_store and not result.need_reload_config
    with Store(dest.db_path) as store:
        assert store.vocab_label_map('domain') == {'books': 'books'}
    assert (dest.cache_dir / 'a' / 'b').read_bytes() == b'cache'
    assert (dest.export_dir / 'report.md').read_text() == 'report'
    assert config.read_bytes() == before
    result = backup.restore(checked, dest, current, config, ['settings'])
    assert result.need_reload_config and not result.need_reopen_store
    actual = tomllib.loads(config.read_text('utf-8'))
    assert actual['web'] == current['web'] and actual['llm'] == current['llm']
    assert actual['general'] == {'timezone': 'Asia/Shanghai'}
    assert (Path(result.backup_dirs['settings']) / 'old').read_bytes() == before


def test_empty_data_is_portable(tmp_path):
    cfg = cfg_at(tmp_path)
    manifest, obj = backup.inspect(backup.create(cfg, {}))
    assert manifest['scope'] == 'data'
    assert not cfg.db_path.exists()
    assert not manifest['settings_included'] and not manifest['credentials']
    assert set(obj.files) == {'data/cache/', 'data/exports/', 'data/digest.sqlite3', 'settings.json'}


def test_encryption_and_pairing(tmp_path, monkeypatch):
    cfg = cfg_at(tmp_path)
    raw = {'llm': {'base_url': 'https://source.test/v1', 'api_key': 'source-secret'},
           'webhook': {'url': 'https://source.test/h?token=key', 'secret': 'source-signing'},
           'bilibili': {'sessdata': 'cookie-value'}}
    current = {'llm': {'base_url': 'https://dest.test', 'api_key': 'dest-secret'},
               'webhook': {'url': 'https://dest.test/h', 'secret': 'dest-signing'}}
    config = tmp_path / 'config.toml'
    with pytest.raises(backup.BackupError):
        backup.create(cfg, raw, 'settings', True, '')
    plain, checked = backup.inspect(backup.create(cfg, raw, 'settings', False, None))
    assert not plain['credentials'] and 'source-secret' not in str(checked.files)
    backup.restore(checked, cfg, current, config, 'settings')
    out = tomllib.loads(config.read_text('utf-8'))
    assert out['llm'] == current['llm'] and out['webhook'] == current['webhook']
    blob = backup.create(cfg, raw, 'settings', True, 'a long password')
    assert b'PK\x03\x04' != blob[:4] and b'source-secret' not in blob
    for candidate, pw in [(blob, ''), (blob, 'incorrect'), (blob[:-1] + bytes([blob[-1] ^ 1]), 'a long password')]:
        with pytest.raises(backup.BackupError):
            backup.inspect(candidate, pw)
    preview, checked = backup.inspect(blob, 'a long password')
    assert preview['encrypted'] and preview['credentials']
    assert 'source-secret' not in repr(preview)
    backup.restore(checked, cfg, current, config, 'settings')
    assert tomllib.loads(config.read_text('utf-8')) == raw
    for env in ('GAZE_LLM_API_KEY', 'GAZE_LLM_BASE_URL', 'CUSTOM_LLM_KEY'):
        with monkeypatch.context() as patch:
            patch.setenv(env, 'managed')
            current['llm']['api_key_env'] = 'CUSTOM_LLM_KEY'
            backup.restore(checked, cfg, current, config, 'settings')
            assert tomllib.loads(config.read_text('utf-8'))['llm'] == current['llm']


@pytest.mark.parametrize('payload', [
    {'web': {'port': 8787}}, {'general': {'data_dir': 'elsewhere'}},
    {'unknown': {'key': 1}}, {'llm': {'api_key': 'any value'}},
    {'llm': {'api_key_env': 'OTHER'}}, {'llm': {'base_url': 'https://user:pw@x.invalid/'}},
    {'webhook': {'url': 'https://example.test/private'}},
    {'render': {'filename': '../export'}}, {'render': {'formats': ['x']}},
    {'digest': {'max_videos_per_day': True}}, {'transcript': {'asr': {'local': {'model': '/absolute'}}}},
])
def test_closed_settings(tmp_path, payload):
    cfg = cfg_at(tmp_path)
    items = zip_items(backup.create(cfg, {}, 'settings'))
    meta = json.loads(items['settings.json']); meta['settings'] = payload
    items['settings.json'] = json.dumps(meta)
    with pytest.raises(backup.BackupError):
        backup.inspect(pack(items.items()))


@pytest.mark.parametrize('extra', ['../escape', 'config.toml', '/data/cache/b', 'data/cache/a/../../z',
                                    'data/cache/C:x', 'data/cache/x\\y', 'data/cache/nul.txt',
                                    'data/cache/../x', 'data/other', 'data/cache/empty.'])
def test_member_allowlist(tmp_path, extra):
    cfg = cfg_at(tmp_path)
    rows = list(zip_items(backup.create(cfg, {}, 'data')).items())
    # ZipInfo's constructor rewrites backslashes on Windows. Inject the
    # original byte in both headers to check the reader, not the writer.
    blob = pack(rows + [(extra.replace('\\', '~'), b'1')])
    if '\\' in extra:
        blob = blob.replace(extra.replace('\\', '~').encode(), extra.encode())
    with pytest.raises(backup.BackupError):
        backup.inspect(blob)


def test_zip_links_and_conflicts(tmp_path):
    cfg = cfg_at(tmp_path)
    rows = list(zip_items(backup.create(cfg, {}, 'data')).items())
    link = zipfile.ZipInfo('data/cache/link')
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    for extras in [[(link, b'../../escape')], [('data/cache/Dir/a', b''), ('data/cache/dir/b', b'')],
                   [('data/cache/a', b''), ('data/cache/a/b', b'')]]:
        with pytest.raises(backup.BackupError):
            backup.inspect(pack(rows + extras))
    with pytest.warns(UserWarning, match='Duplicate name'):
        duplicate = pack(rows + [rows[0]])
    with pytest.raises(backup.BackupError):
        backup.inspect(duplicate)


def test_limits_and_db_schema(tmp_path, monkeypatch):
    cfg = cfg_at(tmp_path)
    rows = zip_items(backup.create(cfg, {}, 'data'))
    with monkeypatch.context() as patch:
        patch.setattr(backup, 'MAX_EXPANDED_BYTES', 1024)
        with pytest.raises(backup.BackupError):
            backup.inspect(pack(rows.items()))
        with pytest.raises(backup.BackupError):
            backup.create(cfg, {}, 'data')
    with monkeypatch.context() as patch:
        patch.setattr(backup, 'MAX_ARCHIVE_BYTES', 32)
        with pytest.raises(backup.BackupError):
            backup.inspect(pack(rows.items()))
    db = tmp_path / 'bad.sqlite3'
    db.write_bytes(rows['data/digest.sqlite3'])
    with closing(sqlite3.connect(db)) as conn:
        conn.execute('CREATE TABLE unknown (x)'); conn.commit()
    for data in (b'damaged', db.read_bytes()):
        with pytest.raises(backup.BackupError):
            backup.inspect(pack((k, data if k == 'data/digest.sqlite3' else v) for k, v in rows.items()))


def test_rollback_includes_db_sidecars_and_trees(tmp_path, monkeypatch):
    cfg = cfg_at(tmp_path)
    _, checked = backup.inspect(backup.create(cfg, {}, 'all'))
    cfg.ensure_dirs()
    config = tmp_path / 'config.toml'
    before = config.read_bytes()
    for suffix in ('', '-wal', '-shm', '-journal'):
        Path(str(cfg.db_path) + suffix).write_bytes(b'old' + suffix.encode())
    (cfg.cache_dir / 'old').write_bytes(b'old cache')
    (cfg.export_dir / 'old').write_bytes(b'old report')
    original = os.replace
    def fail_last_install(src, dst):
        if Path(dst) == config and Path(src).name == 'new':
            raise OSError('injected final swap failure')
        return original(src, dst)
    with monkeypatch.context() as patch:
        patch.setattr(backup.os, 'replace', fail_last_install)
        with pytest.raises(backup.BackupError):
            backup.restore(checked, cfg, {}, config, ['data', 'settings'])
    for suffix in ('', '-wal', '-shm', '-journal'):
        assert Path(str(cfg.db_path) + suffix).read_bytes() == b'old' + suffix.encode()
    assert (cfg.cache_dir / 'old').read_bytes() == b'old cache'
    assert (cfg.export_dir / 'old').read_bytes() == b'old report'
    assert config.read_bytes() == before
    result = backup.restore(checked, cfg, {}, config, 'data')
    assert result.need_reopen_store and config.read_bytes() == before
    for suffix in ('-wal', '-shm', '-journal'):
        assert not Path(str(cfg.db_path) + suffix).exists()
        assert (Path(result.backup_dirs['database']) / (cfg.db_path.name + suffix)).is_file()


def test_scope_settings_only_and_aliases(tmp_path):
    cfg = cfg_at(tmp_path)
    manifest, checked = backup.inspect(backup.create(cfg, {'general': {'timezone': 'UTC'}}, 'settings'))
    assert manifest['scope'] == 'settings' and manifest['settings_included']
    assert set(checked.files) == {'settings.json'}
    assert backup._parts('data') == ('database', 'cache', 'exports')
    assert backup._parts(['db']) == ('database',)
    assert backup._parts({'cache': True, 'settings': False}) == ('cache',)
    for bad in ('nope', [], {'database': 1}, ['database', 'x']):
        with pytest.raises(backup.BackupError):
            backup._parts(bad)


def test_plain_backup_keeps_existing_credentials_and_reports_skips(tmp_path):
    src, dest = cfg_at(tmp_path / 's'), cfg_at(tmp_path / 'd')
    blob = backup.create(src, {'llm': {'item_model': 'new-model'},
                               'bilibili': {'sessdata': 'archived-cookie'}},
                         'settings', False, None)
    _, checked = backup.inspect(blob)
    config = tmp_path / 'd' / 'config.toml'
    current = {'general': {'timezone': 'UTC'}, 'bilibili': {'sessdata': 'live-cookie'},
               'llm': {'base_url': 'https://keep.test', 'api_key': 'live-key'}}
    result = backup.restore(checked, dest, current, config, 'settings')
    out = tomllib.loads(config.read_text('utf-8'))
    assert out['bilibili']['sessdata'] == 'live-cookie'
    assert out['llm'] == {'base_url': 'https://keep.test', 'api_key': 'live-key',
                          'item_model': 'new-model'}
    assert result.restored == ('settings',) and result.need_restart
    skipped = backup.restore(checked, dest, current, config, ['data', 'settings'])
    assert skipped.skipped == ('database', 'cache', 'exports')
    with pytest.raises(backup.BackupError):
        backup.restore(checked, dest, current, config, [])


def test_crafted_metadata_cannot_expose_plaintext_secrets(tmp_path):
    cfg = cfg_at(tmp_path)
    items = zip_items(backup.create(cfg, {}, 'settings', False, None))
    meta = json.loads(items['settings.json'])
    for forged in ({**meta, 'credentials': True},
                   {**meta, 'credentials': False, 'settings': {'llm': {'api_key': 'x'}}}):
        items['settings.json'] = json.dumps(forged)
        with pytest.raises(backup.BackupError):
            backup.inspect(pack(items.items()))
    # Envelope must stay closed: extra top-level keys are refused.
    items['settings.json'] = json.dumps({**meta, 'extra': 1})
    with pytest.raises(backup.BackupError):
        backup.inspect(pack(items.items()))


def test_restore_requires_checked_archive_and_valid_config_target(tmp_path):
    cfg = cfg_at(tmp_path)
    with pytest.raises(backup.BackupError):
        backup.restore(object(), cfg, {}, tmp_path / 'config.toml', 'data')
    _, checked = backup.inspect(backup.create(cfg, {}, 'settings'))
    with pytest.raises(backup.BackupError):
        backup.restore(checked, cfg, {}, tmp_path, 'settings')  # directory target
    assert not (tmp_path / 'gaze-restore-marker').exists()


def make_legacy(cfg, layout, version, omit_usage=False):
    cfg.ensure_dirs()
    with closing(sqlite3.connect(cfg.db_path)) as conn:
        conn.executescript(layout)
        if omit_usage:
            conn.execute('DROP TABLE llm_usage')
        conn.execute("INSERT INTO meta (key, value) VALUES ('schema_version', ?)", (str(version),))
        conn.execute(
            "INSERT INTO watch_events (bvid, title, up_name, duration, video_time, view_at, local_date) "
            "VALUES ('BV1legacy0001', 'legacy title', 'up', 120, 90, 1700000000, '2026-12-11')"
        )
        conn.commit()


@pytest.mark.parametrize('layout,version,omit_usage,password', [
    pytest.param(legacy.V1, 1, True, '', id='v1-no-usage'),
    pytest.param(legacy.V2, 1, False, '', id='v1-with-chapters'),
    pytest.param(legacy.V2, 2, True, '', id='v2-no-usage'),
    pytest.param(legacy.V2, 2, False, 'test-only', id='v2-encrypted'),
])
def test_legacy_preview_preserves_source_and_restore_migrates_before_open(
        tmp_path, layout, version, omit_usage, password):
    src, dest = cfg_at(tmp_path / 'src'), cfg_at(tmp_path / 'dest')
    make_legacy(src, layout, version, omit_usage)
    before = src.db_path.read_bytes()
    blob = backup.create(src, {}, 'data', password=password)
    manifest, checked = backup.inspect(blob, password)
    archived = checked.files['data/digest.sqlite3']
    assert src.db_path.read_bytes() == before
    assert manifest['database']['schema_version'] == version
    result = backup.restore(checked, dest, {}, tmp_path / 'dest' / 'config.toml', 'data')
    assert result.need_reopen_store and checked.files['data/digest.sqlite3'] == archived
    # No Store() startup pass can hide a failure to migrate during restore.
    assert manager.validate_file(dest.db_path) == SCHEMA_VERSION
    with closing(sqlite3.connect(dest.db_path)) as conn:
        assert conn.execute('SELECT COUNT(*) FROM llm_usage').fetchone() == (0,)
        assert conn.execute('SELECT chapters_json FROM video_digests').fetchall() == []
        assert conn.execute('SELECT m.external_id, w.title FROM watch_events w '
                            'JOIN media_items m ON m.id=w.media_id').fetchall() == [('BV1legacy0001', 'legacy title')]


@pytest.mark.parametrize('version', ['1', '2'])
def test_current_schema_with_forged_old_version_is_not_a_legacy_backup(tmp_path, version):
    cfg = cfg_at(tmp_path)
    rows = zip_items(backup.create(cfg, {}, 'database'))
    path = tmp_path / 'forged.sqlite3'
    path.write_bytes(rows['data/digest.sqlite3'])
    with closing(sqlite3.connect(path)) as db:
        db.execute("UPDATE meta SET value=? WHERE key='schema_version'", (version,))
        db.commit()
    rows['data/digest.sqlite3'] = path.read_bytes()
    with pytest.raises(backup.BackupError, match='Gaze schema'):
        backup.inspect(pack(rows.items()))


@pytest.mark.parametrize('failure', ['migration', 'size', 'old-version'])
def test_failed_upgrade_does_not_touch_live_files(tmp_path, monkeypatch, failure):
    src, dest = cfg_at(tmp_path / 'src'), cfg_at(tmp_path / 'dest')
    make_legacy(src, legacy.V2, 2)
    dest.ensure_dirs()
    with Store(dest.db_path) as db:
        db.set_meta('test', 'live data')
    config = tmp_path / 'dest' / 'config.toml'
    cache = dest.cache_dir / 'keep'
    cache.write_bytes(b'live cache')
    files = [dest.db_path, config, cache]
    before = [f.read_bytes() for f in files]
    _, checked = backup.inspect(backup.create(src, {}, 'all'))
    calls = []
    def prepare(staged):
        calls.append(staged)
        assert staged.parent.parent == dest.db_path.parent and staged != dest.db_path
        assert [f.read_bytes() for f in files] == before
        if failure == 'migration':
            raise MigrationError('PRIVATE ' + str(staged))
        if failure == 'old-version':
            return 2
        staged.write_bytes(b'x' * backup.MAX_EXPANDED_BYTES)
        return SCHEMA_VERSION
    monkeypatch.setattr(manager, 'prepare_restore', prepare)
    monkeypatch.setattr(backup, 'MAX_EXPANDED_BYTES', len(checked.files['data/digest.sqlite3']) + 4096)
    with pytest.raises(backup.BackupError) as err:
        backup.restore(checked, dest, {}, config)
    assert 'PRIVATE' not in str(err.value) and str(tmp_path) not in str(err.value)
    assert len(calls) == 1 and not calls[0].parent.exists()
    assert [f.read_bytes() for f in files] == before

def test_unsupported_schema_version_is_rejected(tmp_path):
    cfg = cfg_at(tmp_path)
    rows = zip_items(backup.create(cfg, {}, 'data'))
    db = tmp_path / 'future.sqlite3'
    db.write_bytes(rows['data/digest.sqlite3'])
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("UPDATE meta SET value='99' WHERE key='schema_version'")
        conn.commit()
    with pytest.raises(backup.BackupError, match='数据库 schema 版本不受支持'):
        backup.inspect(
            pack((k, db.read_bytes() if k == 'data/digest.sqlite3' else v) for k, v in rows.items())
        )
