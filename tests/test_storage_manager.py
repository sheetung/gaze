"""Real files and separate processes: no network, server or user home required."""
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from gaze.storage import manager
from gaze.storage.legacy import V1, V2
from gaze.store import Store


def old(path, version=2):
    with closing(sqlite3.connect(path)) as db:
        db.executescript(V1 if version == 1 else V2)
        if version is not None:
            db.execute("INSERT INTO meta VALUES('schema_version',?)", (version,))
        db.execute("INSERT INTO meta VALUES('scheduled_push:2026-12-15','2026-12-16')")
        db.execute("INSERT INTO video_digests(bvid,summary,status) VALUES('sample','saved','done')")
        db.commit()


def invoke(path, script):
    return subprocess.run([sys.executable, '-c',
        'import os,sys,sqlite3\nfrom pathlib import Path\nfrom gaze.storage import manager\n'
        'from gaze.store import Store\np=Path(sys.argv[1])\n' + script, str(path)],
        cwd=Path(__file__).resolve().parents[1], timeout=35, capture_output=True)


def assert_current(path):
    with Store(path) as store:
        assert store.get_meta('schema_version') == '3'
        assert store.get_meta('scheduled_push:2026-12-15') == '2026-12-16'
        assert store.get_video_digest('sample')['summary'] == 'saved'
        assert store._conn.execute('PRAGMA foreign_keys').fetchone()[0] == 1
        assert store._conn.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'


@pytest.mark.parametrize('version', [None, 1, 2])
def test_upgrade_once_with_independent_snapshot(tmp_path, version):
    path = tmp_path / '库 文件.sqlite3'
    old(path, version)
    assert_current(path)
    assert_current(path)
    snapshots = list(tmp_path.rglob('source.sqlite3'))
    assert len(snapshots) == 1 and manager.validate_file(snapshots[0]) == (version or 2)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute('SELECT version FROM schema_migrations ORDER BY version').fetchall() == (
            [(2,), (3,)] if version == 1 else [(3,)])
    assert not list(tmp_path.rglob('pending.json'))
    assert not list(tmp_path.rglob('target.sqlite3'))


def test_wal_only_commit_survives_abrupt_exit(tmp_path):
    path = tmp_path / 'wal.db'
    old(path)
    result = invoke(path, '''db=sqlite3.connect(p)
db.execute('PRAGMA journal_mode=WAL')
db.execute('PRAGMA wal_autocheckpoint=0')
db.execute("INSERT INTO meta VALUES('last_commit','wal-only')")
db.commit()
os._exit(0)''')
    assert result.returncode == 0 and Path(str(path)+'-wal').stat().st_size > 0
    with Store(path) as store:
        assert store.get_meta('last_commit') == 'wal-only'
    with closing(sqlite3.connect(next(tmp_path.rglob('source.sqlite3')))) as db:
        assert db.execute("SELECT value FROM meta WHERE key='last_commit'").fetchone()[0] == 'wal-only'


@pytest.mark.parametrize('after', [False, True])
def test_process_killed_at_switch_recovers(tmp_path, after):
    path = tmp_path / 'digest.sqlite3'
    old(path)
    result = invoke(path, f'''replace = os.replace
def abrupt(src,dst):
    if Path(dst) == p:
        if {after!r}: replace(src,dst)
        os._exit(72)
    replace(src,dst)
manager.os.replace=abrupt
Store(p)''')
    assert result.returncode == 72, result.stderr
    assert list(tmp_path.rglob('pending.json'))
    assert_current(path)
    assert not list(tmp_path.rglob('pending.json'))
    assert not list(tmp_path.rglob('target.sqlite3'))


def test_two_processes_upgrade_only_once(tmp_path):
    path = tmp_path / 'digest.sqlite3'
    old(path)
    with ThreadPoolExecutor(3) as pool:
        results = list(pool.map(lambda _: invoke(path, "with Store(p) as s: assert s.get_meta('schema_version')=='3'"), range(3)))
    assert all(r.returncode == 0 for r in results), [r.stderr for r in results]
    assert len(list(tmp_path.rglob('source.sqlite3'))) == 1
    assert_current(path)


def test_no_space_before_snapshot(tmp_path, monkeypatch):
    path = tmp_path / 'digest.sqlite3'
    old(path)
    before = path.read_bytes()
    monkeypatch.setattr(manager.shutil, 'disk_usage', lambda _: SimpleNamespace(free=0))
    with pytest.raises(manager.MigrationError, match='空间不足'):
        Store(path)
    assert path.read_bytes() == before and not list(tmp_path.rglob('source.sqlite3'))


def test_post_switch_check_failure_reverts(tmp_path, monkeypatch):
    path = tmp_path / 'digest.sqlite3'
    old(path)
    original = manager.validate_file
    def fail(active):
        if active == path:
            raise manager.MigrationError('injected')
        return original(active)
    monkeypatch.setattr(manager, 'validate_file', fail)
    with pytest.raises(manager.MigrationError, match='injected'):
        Store(path)
    assert original(path) == 2
    assert original(next(tmp_path.rglob('source.sqlite3'))) == 2
    monkeypatch.undo()
    assert_current(path)


@pytest.mark.parametrize('case', ['future', 'corrupt', 'trigger', 'unrecognized', 'fake-version'])
def test_unknown_database_is_not_reinitialized(tmp_path, case):
    path = tmp_path / 'digest.sqlite3'
    if case == 'corrupt':
        path.write_bytes(b'not a database')
    elif case == 'unrecognized':
        with closing(sqlite3.connect(path)) as db:
            db.execute('CREATE TABLE foreign_app(id INTEGER)')
    else:
        old(path, {'future':99, 'fake-version':3, 'trigger':2}[case])
        if case == 'trigger':
            with closing(sqlite3.connect(path)) as db:
                db.execute('CREATE TRIGGER xyz AFTER UPDATE ON meta BEGIN SELECT 1; END')
    before = path.read_bytes()
    with pytest.raises(manager.MigrationError):
        Store(path)
    assert path.read_bytes() == before and not list(tmp_path.rglob('source.sqlite3'))


def test_missing_file_during_interruption_never_initializes_empty(tmp_path):
    root = tmp_path / '.digest.sqlite3.migrations'
    root.mkdir()
    (root / 'pending.json').write_text('{"run":"../../x"}', encoding='ascii')
    with pytest.raises(manager.MigrationError):
        Store(tmp_path / 'digest.sqlite3')
    assert not (tmp_path / 'digest.sqlite3').exists()


def test_retry_does_not_grow_a_new_snapshot_on_each_failure(tmp_path, monkeypatch):
    path = tmp_path / 'digest.sqlite3'
    old(path)
    def abort(*args):
        raise ValueError('bad input')
    monkeypatch.setattr(manager, 'upgrade', abort)
    for _ in range(2):
        with pytest.raises(manager.MigrationError):
            Store(path)
        assert len(list(tmp_path.rglob('source.sqlite3'))) == 1
        assert not list(tmp_path.rglob('target.sqlite3'))
        assert manager.validate_file(path) == 2
    monkeypatch.undo()
    assert_current(path)
    assert len(list(tmp_path.rglob('source.sqlite3'))) == 1


def test_retention_keeps_last_and_failed_snapshots(tmp_path):
    import os
    import time
    for index in range(4):
        folder = tmp_path / f'{index:032x}'
        folder.mkdir()
        (folder / 'source.sqlite3').touch()
        if index != 3:
            done = folder / 'complete'
            done.touch()
            when = time.time() - (10 - index) * 86400
            os.utime(done, (when, when))
    manager._expire_snapshots(tmp_path)
    assert {p.name for p in tmp_path.iterdir()} == {f'{i:032x}' for i in [2, 3]}


def test_serve_does_not_start_scheduler_on_unsupported_database(tmp_path, monkeypatch):
    from gaze.web import app
    path = tmp_path / 'future.sqlite3'
    old(path, 42)
    monkeypatch.setattr(app, '_load_cfg', lambda: SimpleNamespace(db_path=path))
    monkeypatch.setattr(app, '_gateway_socket_arg_from_env', lambda: None)
    monkeypatch.setattr(app, '_panel_auth_required', lambda: False)
    monkeypatch.setattr(app.SCHEDULER, 'start', lambda: pytest.fail('started prematurely'))
    with pytest.raises(SystemExit, match='版本不受支持'):
        app.serve()


def test_diagnostics_show_only_fixed_migration_info(tmp_path):
    from gaze.web.diagnostics import _storage_info
    path = tmp_path / 'db'
    assert not _storage_info(path) and not path.exists()
    old(path)
    assert_current(path)
    fields = _storage_info(path)
    assert fields['数据库版本'] == 3 and fields['最近迁移'].startswith('2 → 3，成功')
    assert 'sample' not in str(fields) and str(path) not in str(fields)
