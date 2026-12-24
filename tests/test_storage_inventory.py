import json
import os
import time
from types import SimpleNamespace

import pytest

from gaze.providers import bilibili_audio
from gaze.storage import inventory


_COVER = 'cache/covers/thumb-' + 'a' * 32 + '.img'
_FRAME = 'cache/frames/BV0000000001/preview-1.jpg'
_SNAP = 'cache/snapshots/snapshots/BV0000000001-p1-s2-abcdef123456.jpg'
_TEMP = '.asr/tmp/gaze-bili-' + 'b' * 32 + '.m4a'


@pytest.fixture
def cfg(tmp_path):
    return SimpleNamespace(data_dir=tmp_path / 'data')


def put(cfg, name, data=b'abc', *, age=0):
    path = cfg.data_dir / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if age:
        stamp = time.time() - age * 3600
        os.utime(path, (stamp, stamp))
    return path


def test_inventory_exclusive_private_and_protected(cfg, tmp_path):
    groups = {
        'database': ['digest.sqlite3' + s for s in ('', '-wal', '-shm', '-journal')],
        'settings': ['.asr/consent.json', tmp_path / 'private.toml', tmp_path / 'gateway-users'],
        'snapshots': [_SNAP], 'frames': [_FRAME], 'covers': [_COVER],
        'exports': ['exports/2000-01-01-bilibili-daily.md'],
        'logs': ['diagnostics.sqlite3', 'diagnostics.sqlite3-wal'],
        'migrations': ['.digest.sqlite3.migrations/run/source.sqlite3'],
        'rollback': ['.gaze-restore-old/old', '.gaze-restore.pending'],
        'models': ['.asr/tiny/model.bin', '.asr/base/tokenizer.json'],
        'dependencies': ['.asr/lib/package/file', '.asr/extractor/file'],
        'temporary': [_TEMP],
        'backup_work': ['.gaze-backup-work/' + _COVER],
        'other': ['cache/frames/private.jpg',
                  'cache/covers/thumb-abc.img', 'private.txt', '.asr/tmp/private.m4a'],
    }
    paths = {k: [put(cfg, n) for n in names] for k, names in groups.items()}
    config = tmp_path / 'private.toml'
    report = inventory.classify(cfg, config)
    rows = {r['key']: r for r in report['categories']}
    assert report['total_bytes'] >= report['free_bytes'] >= 0
    assert report['skipped'] == 0
    assert report['reclaimable_count'] == 3 and report['reclaimable_bytes'] == 9
    assert rows['temporary']['eligible_count'] == 0
    assert {k: r['count'] for k, r in rows.items()} == {k: len(v) for k, v in groups.items()}
    assert all(r['bytes'] == 3 * r['count'] for r in rows.values())
    selected = [k for k, r in rows.items() if r['cleanable']]
    assert set(selected) == {'snapshots', 'frames', 'covers', 'temporary'}
    ticket = inventory.plan(cfg, selected, config)
    assert ticket.summary == {'count': 3, 'bytes': 9, 'kinds': selected}
    public = json.dumps([report, ticket.summary]) + repr(ticket)
    assert 'private' not in public and 'BV0000' not in public and tmp_path.name not in public
    assert inventory.execute(cfg, ticket, config) == dict(removed=3, bytes=9, failed=0, skipped=0)
    for kind, files in paths.items():
        for file in files:
            assert file.exists() == (kind not in ('snapshots', 'frames', 'covers'))


@pytest.mark.parametrize('kinds', [None, [], 'covers', ['covers', 'covers'], ['../cache'],
                                  ['covers', 'settings'], ['all'], ['exports'], ['logs'], [{}]])
def test_reject_bad_requests(cfg, kinds):
    with pytest.raises(ValueError):
        inventory.plan(cfg, kinds)


def test_protect_config_and_reject_forged_or_replayed_plan(cfg, tmp_path):
    config = put(cfg, _COVER)
    report = inventory.classify(cfg, config)
    assert [(r['key'], r['count']) for r in report['categories'] if r['bytes']] == [('settings', 1)]
    ticket = inventory.plan(cfg, ['covers'], config)
    assert ticket.summary['count'] == 0
    for invalid in (ticket.summary, type(ticket)(), object()):
        with pytest.raises(ValueError):
            inventory.execute(cfg, invalid, config)
    ticket.summary['kinds'].append('settings')
    assert inventory.execute(cfg, ticket, config)['removed'] == 0
    with pytest.raises(ValueError):
        inventory.execute(cfg, ticket, config)
    with pytest.raises(ValueError):
        inventory.execute(cfg, inventory.plan(cfg, ['covers']), tmp_path / 'new.toml')
    assert config.exists()


def test_recheck_identity_size_time_and_no_extra_deletion(cfg):
    cover, frame, snap = [put(cfg, name) for name in (_COVER, _FRAME, _SNAP)]
    ticket = inventory.plan(cfg, ['covers', 'frames', 'snapshots'])
    extra = put(cfg, _COVER.replace('a' * 32, 'd' * 32))
    old = cover.stat().st_mtime_ns
    cover.rename(cover.with_suffix('.old'))
    put(cfg, _COVER, b'xyz')
    os.utime(cover, ns=(old, old))
    frame.write_bytes(b'longer')
    os.utime(snap, (1000000000, 1000000000))
    assert inventory.execute(cfg, ticket) == dict(removed=0, bytes=0, skipped=3, failed=0)
    assert all(p.exists() for p in (cover, frame, snap, extra))


def test_audio_expiry_and_active_locks(cfg):
    expired = put(cfg, _TEMP, age=25)
    fresh = put(cfg, _TEMP.replace('b' * 32, 'c' * 32), age=23)
    unknown = put(cfg, _TEMP + '.partial', age=100)
    nested = put(cfg, _TEMP.replace('/tmp/', '/tmp/nested/'), age=100)
    ticket = inventory.plan(cfg, ['temporary'])
    assert ticket.summary['count'] == 1
    with expired.open('r+b') as handle:
        bilibili_audio._lock(handle)
        assert inventory.plan(cfg, ['temporary']).summary['count'] == 0
        assert inventory.execute(cfg, ticket)['skipped'] == 1
    assert inventory.execute(cfg, inventory.plan(cfg, ['temporary']))['removed'] == 1
    assert not expired.exists() and all(p.exists() for p in (fresh, unknown, nested))


def test_hardlinks_and_replaced_parent(cfg):
    cover, frame = put(cfg, _COVER), put(cfg, _FRAME)
    os.link(cover, cfg.data_dir / 'protected')
    assert inventory.classify(cfg)['skipped'] == 2
    ticket = inventory.plan(cfg, ['covers', 'frames'])
    assert ticket.summary['count'] == 1
    moved = frame.parent.rename(frame.parent.with_name('old'))
    frame.parent.mkdir()
    (moved / frame.name).rename(frame)
    assert inventory.execute(cfg, ticket)['skipped'] == 1
    assert cover.exists() and frame.exists()


def test_symlinks_never_followed(cfg, tmp_path):
    cover = put(cfg, _COVER)
    ticket = inventory.plan(cfg, ['covers'])
    moved = cover.parent.rename(tmp_path / 'outside')
    try:
        cover.parent.symlink_to(moved, target_is_directory=True)
    except OSError:
        pytest.skip('OS does not permit creating symlinks')
    assert inventory.execute(cfg, ticket)['skipped'] == 1
    assert inventory.classify(cfg)['skipped'] == 1
    assert inventory.plan(cfg, ['covers']).summary['count'] == 0
    assert (moved / cover.name).exists()


def test_config_alias_and_link_after_preview(cfg, tmp_path):
    cover = put(cfg, _COVER)
    alias = cfg.data_dir / 'cache' / '..' / _COVER
    assert inventory.plan(cfg, ['covers'], alias).summary['count'] == 0
    config = tmp_path / 'config.toml'
    ticket = inventory.plan(cfg, ['covers'], config)
    assert ticket.summary['count'] == 1
    try:
        config.symlink_to(cover)
    except OSError:
        pytest.skip('OS does not permit creating symlinks')
    assert inventory.execute(cfg, ticket, config)['skipped'] == 1
    assert cover.exists()


def test_one_failure_does_not_hide_success_or_disclose_path(cfg, monkeypatch):
    cover = put(cfg, _COVER)
    frame = put(cfg, _FRAME)
    ticket = inventory.plan(cfg, ['frames', 'covers'])
    unlink = os.unlink

    def deny_cover(name, **kwargs):
        if os.path.basename(name) == cover.name:
            raise PermissionError(str(cover))
        return unlink(name, **kwargs)

    monkeypatch.setattr(os, 'unlink', deny_cover)
    assert inventory.execute(cfg, ticket) == dict(removed=1, bytes=3, failed=1, skipped=0)
    assert cover.exists() and not frame.exists()


def test_expiry_is_rechecked_after_clock_change(cfg, monkeypatch):
    audio = put(cfg, _TEMP, age=25)
    ticket = inventory.plan(cfg, ['temporary'])
    assert ticket.summary['count'] == 1
    monkeypatch.setattr(time, 'time_ns', lambda: audio.stat().st_mtime_ns + 24 * 3600 * 10**9)
    assert inventory.execute(cfg, ticket)['skipped'] == 1
    assert audio.exists()
