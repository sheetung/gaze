"""Offline restore tests; abrupt exits run only in a disposable child process."""
import hashlib
import json
import subprocess
import sys
import tomllib
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from gaze import backup
from gaze.config import _ENV_OVERRIDES, load_config
from gaze.storage import manager, restore_guard


@pytest.fixture
def sample(tmp_path, monkeypatch):
    for env in (*_ENV_OVERRIDES, 'GAZE_CONFIG_PATH', 'OPENAI_API_KEY'):
        monkeypatch.delenv(env, raising=False)
    config = tmp_path / 'config.toml'
    config.write_text('[general]\ndata_dir="./work"\ntimezone="UTC"\n', encoding='utf-8')
    cfg = load_config(config)
    cfg.ensure_dirs()
    (cfg.cache_dir / 'file').write_bytes(b'x' * (2**20 + 8))
    (cfg.export_dir / 'report').write_bytes(b'new')
    blob = backup.create(cfg, {'general': {'timezone': 'Asia/Shanghai'}}, 'all')
    (tmp_path / 'in.zip').write_bytes(blob)
    _, checked = backup.inspect(blob)
    old = {config: config.read_bytes(), cfg.cache_dir / 'file': b'old', cfg.export_dir / 'report': b'old'}
    for suffix in ('', '-wal', '-shm', '-journal'):
        old[Path(str(cfg.db_path) + suffix)] = b'original' + suffix.encode()
    for path, value in old.items():
        path.write_bytes(value)
    return cfg, config, checked, old


def disk_input(checked, tmp_path):
    files, digests = dict(checked.files), {}
    for i, (name, payload) in enumerate(files.items()):
        if name == 'settings.json' or name.endswith('/'):
            continue
        files[name] = tmp_path / f'{i}.part'
        files[name].write_bytes(payload)
        digests[name] = hashlib.sha256(payload).hexdigest()
    return replace(checked, files=files, digests=digests)


def test_disk_input_chunks_and_no_legacy_limit(sample, tmp_path, monkeypatch):
    cfg, config, checked, old = sample
    incoming = disk_input(checked, tmp_path)
    monkeypatch.setattr(backup, 'MAX_EXPANDED_BYTES', 1)
    events = []
    result = backup.restore(incoming, cfg, {}, config, 'data', lambda *args: events.append(args))
    copied = [done for stage, done, total in events if stage == 'restore_copy']
    assert copied[0] == 0 and max(b - a for a, b in zip(copied, copied[1:])) <= 2**20
    assert events[-1][0] == 'restore_swap' and events[-1][1] == events[-1][2]
    assert manager.validate_file(cfg.db_path) == 3
    assert (cfg.cache_dir / 'file').read_bytes() == checked.files['data/cache/file']
    assert config.read_bytes() == old[config]
    assert set(result.backup_dirs) == {'database', 'cache', 'exports'}
    assert not backup.recover_interrupted(cfg, config)


def test_reject_changed_staging_before_swap(sample, tmp_path):
    cfg, config, checked, old = sample
    incoming = disk_input(checked, tmp_path)
    incoming.files['data/exports/report'].write_bytes(b'bad')
    with pytest.raises(backup.BackupError, match='校验失败'):
        backup.restore(incoming, cfg, {}, config)
    assert all(path.read_bytes() == value for path, value in old.items())
    assert not list(tmp_path.rglob('.gaze-restore*'))


def test_aggregate_space_checked_before_staging(sample, monkeypatch):
    cfg, config, checked, old = sample
    free = (4 << 20) + (1 << 20) + 8192  # either tree or DB fits alone, not both
    monkeypatch.setattr(restore_guard.shutil, 'disk_usage', lambda _: SimpleNamespace(free=free))
    with pytest.raises(backup.BackupError, match='空间不足'):
        backup.restore(checked, cfg, {}, config)
    assert all(path.read_bytes() == value for path, value in old.items())
    assert not list(cfg.data_dir.glob('.gaze-restore*'))


def test_space_on_separate_settings_volume_includes_old_copy(sample, monkeypatch):
    cfg, config, _, _ = sample
    original_stat = Path.stat

    def fake_stat(path, **kwargs):
        if path == config.parent:
            return SimpleNamespace(st_dev=-1, st_mode=original_stat(path).st_mode)
        return original_stat(path, **kwargs)

    monkeypatch.setattr(Path, 'stat', fake_stat)
    monkeypatch.setattr(restore_guard.shutil, 'disk_usage', lambda path: SimpleNamespace(
        free=(4 << 20) + 10 if path == config.parent else (10 << 20)))
    with pytest.raises(backup.BackupError, match='空间不足'):
        restore_guard._preflight(cfg.data_dir / '.gaze-restore.pending', {'settings': config.parent / 'save'},
                                 {'settings': 10}, [SimpleNamespace(dest=config)], ['original'])


def test_reject_linked_source_and_destination_tree(sample, tmp_path):
    cfg, config, checked, old = sample
    incoming = disk_input(checked, tmp_path)
    private = tmp_path / 'untouched'
    private.write_bytes(b'keep')
    other = incoming.files['data/cache/file']
    try:
        linked = tmp_path / 'linked'
        linked.hardlink_to(other)
    except OSError:
        pytest.skip('Hard links unavailable')
    with pytest.raises(backup.BackupError):
        backup.restore(incoming, cfg, {}, config)
    linked.unlink()
    (cfg.cache_dir / 'external').hardlink_to(private)
    with pytest.raises(backup.BackupError):
        backup.restore(incoming, cfg, {}, config)
    assert private.read_bytes() == b'keep' and all(path.read_bytes() == value for path, value in old.items())


_CHILD = '''
import os, sys, tomllib
from pathlib import Path
from gaze import backup
from gaze.config import load_config
config = Path(sys.argv[1])
cfg = load_config(config)
_, checked = backup.inspect((config.parent / 'in.zip').read_bytes())
original = os.replace
count = 0
def move(source, dest):
    global count
    original(source, dest)
    if Path(dest).name != '.gaze-restore.pending':
        count += 1
        if count == int(sys.argv[2]):
            os._exit(77)
os.replace = move
backup.restore(checked, cfg, tomllib.loads(config.read_text('utf-8')), config)
'''


def crash(config, at):
    process = subprocess.run([sys.executable, '-X', 'utf8', '-c', _CHILD, str(config), str(at)],
                             cwd=Path(__file__).resolve().parents[1], timeout=30)
    assert process.returncode == 77


@pytest.mark.parametrize('at', [1, 4, 5, 6, 8, 10])
def test_process_exit_restores_wal_both_trees_and_config(sample, at):
    cfg, config, _, old = sample
    crash(config, at)
    assert load_config(config).data_dir == cfg.data_dir
    assert backup.recover_interrupted(cfg, config)
    assert all(path.read_bytes() == value for path, value in old.items())
    assert not backup.recover_interrupted(cfg, config)
    assert not list(config.parent.rglob('.gaze-restore*'))


@pytest.mark.parametrize('change', ['tree', 'wal', 'run', 'intent', 'config'])
def test_restart_never_overwrites_an_uncertain_target(sample, change):
    cfg, config, _, old = sample
    crash(config, 10)
    marker = cfg.data_dir / '.gaze-restore.pending'
    if change in ('tree', 'wal', 'config'):
        path = {'tree': cfg.cache_dir / 'file', 'wal': Path(str(cfg.db_path) + '-wal'),
                'config': config}[change]
        path.write_bytes(b'unrelated')
    elif change == 'run':
        state = json.loads(marker.read_bytes())
        state['run'] = '../other'
        marker.write_text(json.dumps(state), encoding='ascii')
    else:
        next(cfg.data_dir.glob('.gaze-restore-*/.intent')).unlink()
    before = {path: path.read_bytes() for path in old if path.exists()}
    with pytest.raises(backup.BackupError, match='停止写入'):
        backup.recover_interrupted(cfg, config)
    assert marker.exists() and before == {path: path.read_bytes() for path in old if path.exists()}


def test_post_swap_validation_failure_rolls_back(sample, monkeypatch):
    cfg, config, checked, old = sample
    validate = manager.validate_file

    def fail_live(path):
        if path == cfg.db_path:
            raise manager.MigrationError('test failure')
        return validate(path)

    monkeypatch.setattr(manager, 'validate_file', fail_live)
    with pytest.raises(backup.BackupError):
        backup.restore(checked, cfg, tomllib.loads(config.read_text('utf-8')), config)
    assert all(path.read_bytes() == value for path, value in old.items())
    assert not list(config.parent.rglob('.gaze-restore*'))
