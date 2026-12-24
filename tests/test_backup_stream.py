"""Offline streaming archive tests. All inputs and SQLite files are synthetic."""
import hashlib
import json
import os
import sqlite3
import stat
import struct
import zipfile
import zlib
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from gaze import backup, backup_stream as stream
from gaze.storage import legacy, manager
from gaze.storage.schema import SCHEMA_VERSION
from gaze.store import Store


@pytest.fixture
def cfg(tmp_path):
    # No configuration/environment lookup: only the path properties are needed.
    data = tmp_path / 'data'
    result = SimpleNamespace(data_dir=data, db_path=data / 'digest.sqlite3',
                             cache_dir=data / 'cache', export_dir=data / 'exports')
    result.cache_dir.mkdir(parents=True)
    result.export_dir.mkdir()
    return result


@pytest.fixture
def workspace(tmp_path):
    folder = tmp_path / 'preview'
    folder.mkdir()
    return folder


def test_online_wal_and_old_reader(cfg, tmp_path, workspace):
    output = tmp_path / 'all.zip'
    raw = {'llm': {'api_key': 'synthetic-secret'}, 'web': {'port': 1234}}
    (cfg.cache_dir / 'snapshots').mkdir()
    (cfg.cache_dir / 'snapshots' / '测试.jpg').write_bytes(b'synthetic')
    (cfg.export_dir / 'empty').touch()
    (cfg.export_dir / 'report.md').write_bytes(b'report ' * 1000)
    stages = []
    with Store(cfg.db_path) as store:
        for private in ('.digest.sqlite3.migrations', '.gaze-restore-test', '.asr'):
            (cfg.data_dir / private).mkdir()
            (cfg.data_dir / private / 'private').write_bytes(b'do not export')
        store.add_vocab_term('domain', 'test', 'test')
        assert Path(str(cfg.db_path) + '-wal').exists()
        stream.create_file(cfg, raw, output, 'all', progress=lambda *args: stages.append(args))
    with zipfile.ZipFile(output) as archive:
        assert archive.getinfo(backup._DB).compress_type == zipfile.ZIP_DEFLATED
        assert archive.getinfo('data/exports/report.md').compress_type == zipfile.ZIP_DEFLATED
    old, _ = backup.inspect(output.read_bytes())
    manifest, checked = stream.inspect_file(output, workspace, progress=lambda *args: stages.append(args))
    assert manifest == old
    assert {row[0] for row in stages} == {'snapshot', 'archive', 'verify'}
    assert all(0 <= done <= total for _, done, total in stages)
    assert checked.files['data/cache/'] == b''
    assert checked.files['data/exports/empty'].stat().st_size == 0
    assert checked.files['data/cache/snapshots/测试.jpg'].read_bytes() == b'synthetic'
    assert json.loads(checked.files['settings.json'])['settings'] == {'llm': {}}
    assert all('private' not in key for key in checked.files)
    for name, item in checked.files.items():
        if isinstance(item, Path):
            assert item.is_relative_to(workspace)
            assert checked.digests[name] == hashlib.sha256(item.read_bytes()).hexdigest()
    with Store(checked.files[backup._DB]) as db:
        assert db.vocab_label_map('domain') == {'test': 'test'}


def test_beyond_both_old_limits(cfg, tmp_path, workspace, monkeypatch):
    size = backup.MAX_EXPANDED_BYTES + 1
    with (cfg.cache_dir / 'large').open('wb') as file:
        file.truncate(size)
    output = tmp_path / 'large.zip'
    events = []
    with monkeypatch.context() as patch:
        patch.setattr(Path, 'read_bytes', lambda *_: pytest.fail('whole-file read'))
        stream.create_file(cfg, {}, output)
        assert output.stat().st_size > backup.MAX_ARCHIVE_BYTES
        manifest, checked = stream.inspect_file(output, workspace, progress=lambda *args: events.append(args))
    assert manifest['total_bytes'] > backup.MAX_EXPANDED_BYTES
    assert checked.files['data/cache/large'].stat().st_size == size
    assert events[-1][1] == events[-1][2] == manifest['total_bytes']
    assert len(events) >= 257


def test_zip64_directory_and_sizes(cfg, tmp_path, workspace, monkeypatch):
    monkeypatch.setattr(zipfile, 'ZIP64_LIMIT', 64)
    (cfg.cache_dir / 'large').write_bytes(b'a' * 1000)
    output = tmp_path / 'wide.zip'
    stream.create_file(cfg, {}, output, 'cache')
    assert b'PK\x06\x06' in output.read_bytes()
    with zipfile.ZipFile(output) as archive:
        assert archive.testzip() is None
    _, checked = stream.inspect_file(output, workspace)
    assert checked.files['data/cache/large'].read_bytes() == b'a' * 1000


@pytest.mark.parametrize('password', [None, 'synthetic-password'])
def test_old_packages_preserve_legacy_until_migration(cfg, tmp_path, workspace, password):
    with closing(sqlite3.connect(cfg.db_path)) as db:
        db.executescript(legacy.V1)
        db.execute("INSERT INTO meta (key,value) VALUES ('schema_version','1')")
        db.commit()
    output = tmp_path / 'legacy'
    blob = backup.create(cfg, {}, 'data', password=password)
    output.write_bytes(blob)
    preview, checked = stream.inspect_file(output, workspace, password)
    assert preview == backup.inspect(blob, password)[0]
    assert preview['database']['schema_version'] == 1
    target = tmp_path / 'target'
    target.mkdir()
    dest = SimpleNamespace(data_dir=target, db_path=target / 'digest.sqlite3')
    backup.restore(checked, dest, {}, tmp_path / 'settings.toml', 'database')
    assert manager.validate_file(dest.db_path) == SCHEMA_VERSION
    assert manager.validate_file(checked.files[backup._DB]) == 1
    assert manager.validate_file(cfg.db_path) == 1
    assert output.read_bytes() == blob


def test_high_ratio_db_and_export_roundtrip(cfg, tmp_path, workspace):
    with Store(cfg.db_path):
        pass
    with closing(sqlite3.connect(cfg.db_path)) as db:
        db.execute('CREATE TABLE padding (x BLOB)')
        db.execute('INSERT INTO padding VALUES (zeroblob(8388608))')
        db.execute('DROP TABLE padding')
        db.commit()
    (cfg.export_dir / 'repeated.md').write_bytes(b'x' * 4 * stream._CHUNK)
    output = tmp_path / 'repetitive'
    stream.create_file(cfg, {}, output)
    with zipfile.ZipFile(output) as archive:
        for_db = archive.getinfo(backup._DB)
        assert for_db.file_size > for_db.compress_size * 200
        assert archive.getinfo('data/exports/repeated.md').compress_type == zipfile.ZIP_DEFLATED
    preview, checked = stream.inspect_file(output, workspace)
    assert preview['database']['schema_version'] == SCHEMA_VERSION
    assert checked.files['data/exports/repeated.md'].stat().st_size == 4 * stream._CHUNK


def test_new_encrypted_credentials(cfg, tmp_path, workspace):
    output = tmp_path / 'encrypted'
    raw = {'bilibili': {'sessdata': 'synthetic'}}
    with pytest.raises(backup.BackupError):
        stream.create_file(cfg, raw, output, 'settings', True)
    stream.create_file(cfg, raw, output, 'settings', True, 'test')
    assert output.read_bytes().startswith(b'GAZEBK02')
    with pytest.raises(backup.BackupError):
        stream.inspect_file(output, workspace, 'wrong')
    assert not list(workspace.iterdir())
    manifest, checked = stream.inspect_file(output, workspace, 'test')
    assert manifest['credentials'] and 'synthetic' not in str(manifest)
    assert json.loads(checked.files['settings.json'])['settings'] == raw
    assert not any(p.is_file() for p in workspace.rglob('*'))


def _pack(cfg, path, name='data/cache/x', content=b'test'):
    meta = backup.inspect(backup.create(cfg, {}, 'cache'))[1].files['settings.json']
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(name, content)
        archive.writestr('data/cache/', b'')
        archive.writestr('settings.json', meta)


@pytest.mark.parametrize('case', ['ratio', 'overshoot', 'crc', 'count', 'forged_length', 'overlap', 'link', 'traversal'])
def test_reject_invalid_archives(cfg, tmp_path, workspace, case):
    output = tmp_path / 'invalid'
    _pack(cfg, output, 'data/cache/../x' if case == 'traversal' else 'data/cache/x',
          b'x' * (4 * 1024 * 1024) if case == 'ratio' else b'test')
    blob = bytearray(output.read_bytes())
    central = blob.index(b'PK\x01\x02')
    if case in ('overshoot', 'crc'):
        # A forged shorter size and matching prefix CRC can fool ZipExtFile.
        for index in (14, central + 16):
            struct.pack_into('<I', blob, index, zlib.crc32(b'te'))
            if case == 'overshoot':
                struct.pack_into('<I', blob, index + 8, 2)
    elif case == 'ratio':
        struct.pack_into('<I', blob, central + 24, 0xfffffffe)
    elif case == 'count':
        struct.pack_into('<HH', blob, len(blob) - 14, 1, 1)
    elif case == 'forged_length':
        struct.pack_into('<I', blob, len(blob) - 10, 0xffffffff)
    elif case == 'overlap':
        struct.pack_into('<I', blob, blob.index(b'PK\x01\x02', central + 1) + 42, 0)
    elif case == 'link':
        struct.pack_into('<I', blob, central + 38, stat.S_IFLNK << 16)
    output.write_bytes(blob)
    with pytest.raises(backup.BackupError):
        stream.inspect_file(output, workspace)
    assert not list(workspace.iterdir())


def test_deflate_bomb_rejected_before_expansion(cfg, tmp_path, workspace, monkeypatch):
    output = tmp_path / 'bomb'
    _pack(cfg, output, content=b'0' * (4 * stream._CHUNK))
    assert output.stat().st_size < 8192
    monkeypatch.setattr(stream.shutil, 'disk_usage', lambda _: SimpleNamespace(free=stream._RESERVE + stream._CHUNK))
    monkeypatch.setattr(stream, '_chunks', lambda *_: pytest.fail('unexpected inflation'))
    with pytest.raises(backup.BackupError, match='空间'):
        stream.inspect_file(output, workspace)
    assert not list(workspace.iterdir())


def test_live_space_recheck_and_cleanup(cfg, tmp_path, workspace, monkeypatch):
    output = tmp_path / 'result'
    (cfg.cache_dir / 'x').write_bytes(b'x' * (stream._CHUNK + 1))

    def consume(stage, done, total):
        if done:
            monkeypatch.setattr(stream.shutil, 'disk_usage', lambda _: SimpleNamespace(free=0))

    with pytest.raises(backup.BackupError, match='空间'):
        stream.create_file(cfg, {}, output, 'cache', progress=consume)
    assert not output.exists() and not list(tmp_path.glob('.gaze-create-*'))
    monkeypatch.undo()
    stream.create_file(cfg, {}, output, 'cache')
    with pytest.raises(backup.BackupError, match='空间'):
        stream.inspect_file(output, workspace, progress=consume)
    assert not list(workspace.iterdir())


def test_no_nested_secrets_or_hardlinks(cfg, tmp_path):
    output = tmp_path / 'result'
    private = cfg.cache_dir / 'config.toml'
    private.touch()
    with pytest.raises(backup.BackupError):
        stream.create_file(cfg, {}, output, 'cache')
    private.unlink()
    other = tmp_path / 'private'
    other.touch()
    os.link(other, cfg.cache_dir / 'alias')
    with pytest.raises(backup.BackupError):
        stream.create_file(cfg, {}, output, 'cache')
    assert not output.exists()


@pytest.mark.parametrize('limit', ['MAX_ENTRIES', 'MAX_SETTINGS_BYTES'])
def test_metadata_caps_apply_in_both_directions(cfg, tmp_path, workspace, monkeypatch, limit):
    output = tmp_path / 'ordinary'
    stream.create_file(cfg, {}, output, 'cache')
    monkeypatch.setattr(backup, limit, 1)
    with pytest.raises(backup.BackupError):
        stream.inspect_file(output, workspace)
    with pytest.raises(backup.BackupError):
        stream.create_file(cfg, {}, tmp_path / 'rejected', 'cache')
    assert not list(workspace.iterdir()) and not (tmp_path / 'rejected').exists()


def test_streaming_database_independent_of_legacy_byte_caps(cfg, tmp_path, workspace, monkeypatch):
    with Store(cfg.db_path):
        pass
    monkeypatch.setattr(backup, 'MAX_EXPANDED_BYTES', 1)
    monkeypatch.setattr(backup, 'MAX_ARCHIVE_BYTES', 1)
    output = tmp_path / 'db'
    stream.create_file(cfg, {}, output, 'database')
    manifest, checked = stream.inspect_file(output, workspace)
    assert manifest['database']['size'] == checked.files[backup._DB].stat().st_size > 1
