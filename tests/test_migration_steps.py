"""Exercise offline migrations independently of Store and startup recovery."""
import sqlite3
from contextlib import closing

import pytest

from gaze import __version__
from gaze.storage import steps
from gaze.storage.legacy import V1, V2
from gaze.storage.schema import SCHEMA


def _open(ddl, version=None, *, autocommit=False):
    db = sqlite3.connect(':memory:', isolation_level=None if autocommit else '')
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA foreign_keys=ON')
    db.executescript(ddl)
    if version:
        db.execute("INSERT INTO meta VALUES ('schema_version',?)", (str(version),))
        db.commit()
    return db


def _rows(db, sql):
    return [tuple(row) for row in db.execute(sql)]


def _layout(db):
    return _rows(db, 'SELECT type,name,tbl_name,sql FROM sqlite_schema ORDER BY type,name')


def _seed(db):
    db.executescript('''
        INSERT INTO watch_events(event_id,bvid,local_date,view_at,duration,video_time,progress,raw_json) VALUES
            (5,'shared','2025-12-01',100,60,72,1,'{"keep":true}'),
            (8,'shared','2025-12-01',101,60,0,30,NULL),
            (29,'watched-only','2025-12-02',102,0,0,-1,'{}'),
            (77,'deleted','2025-12-01',103,0,0,0,NULL);
        DELETE FROM watch_events WHERE event_id=77;
        INSERT INTO video_meta(bvid,title,pages_json) VALUES
            ('shared','测试','[{"cid":3}]'), ('meta-only',NULL,NULL);
        INSERT INTO transcripts(bvid,text,segments_json,coverage) VALUES
            ('shared','字幕','[{"start":0}]',.88), ('text-only','无元数据',NULL,.5);
        INSERT INTO frame_notes(bvid,frames_json) VALUES ('frame-only','[{}]');
        INSERT INTO video_digests(bvid,status,summary,error) VALUES
            ('shared','done','原文',NULL), ('digest-only','partial','', '原错误');
        INSERT INTO video_tags(bvid,topics_json) VALUES ('tag-only','["话题"]');
        INSERT INTO meta VALUES ('scheduled_push:2025-12-01','2025-12-02');
        INSERT INTO daily_digests(local_date,overview_md) VALUES ('2025-12-01','旧日报');
        INSERT INTO tag_vocab(dimension,key,label) VALUES ('topic','a','词库');
        INSERT INTO llm_usage(id,created_at,local_date,model,total_tokens) VALUES (9,1,'2025-12-01','mock',52);
    ''')


@pytest.mark.parametrize('ddl,version', [(V1, 1), (V2, 1), (V2, 2)])
def test_mapping_preserves_every_value_and_real_steps(ddl, version):
    with closing(_open(ddl, version)) as db, closing(_open(SCHEMA)) as fresh:
        _seed(db)
        if ddl == V2:
            db.execute("UPDATE video_digests SET chapters_json='[1]' WHERE bvid='shared'")
            db.commit()
        old = {}
        for table in steps._TABLES:
            cols = [r[1] for r in db.execute(f'PRAGMA table_info({table})')]
            old[table] = (cols, _rows(db, f'SELECT rowid,* FROM {table} ORDER BY rowid'))
        unchanged = {table: _rows(db, f'SELECT * FROM {table}')
                     for table in ('daily_digests', 'tag_vocab', 'llm_usage')}
        steps.upgrade(db, version)
        assert not db.in_transaction
        assert _layout(db) == _layout(fresh)
        assert _rows(db, 'PRAGMA integrity_check') == [('ok',)]
        assert not _rows(db, 'PRAGMA foreign_key_check')
        assert _rows(db, 'SELECT * FROM meta ORDER BY key') == [
            ('scheduled_push:2025-12-01', '2025-12-02'), ('schema_version', '3')]
        assert _rows(db, 'SELECT platform,external_id,part_id FROM media_items ORDER BY external_id') == [
            ('bilibili', key, '') for key in ('digest-only', 'frame-only', 'meta-only', 'shared',
                                              'tag-only', 'text-only', 'watched-only')]
        for table, (cols, expected) in old.items():
            projection = ','.join('m.external_id' if col == 'bvid' else 'n.' + col for col in cols)
            assert _rows(db, f'''SELECT n.rowid,{projection} FROM {table} n
                                 JOIN media_items m ON m.id=n.media_id ORDER BY n.rowid''') == expected
        for table, rows in unchanged.items():
            assert _rows(db, f'SELECT * FROM {table}') == rows
        history = _rows(db, 'SELECT * FROM schema_migrations ORDER BY version')
        assert [row[0] for row in history] == list(range(version + 1, 4))
        assert all(r[2] == __version__ and r[3] > 0 and r[4] >= 0 and len(r[5]) == 64 for r in history)
        steps.upgrade(db, 3)
        assert _rows(db, 'SELECT * FROM schema_migrations ORDER BY version') == history
        assert _rows(db, 'SELECT * FROM sqlite_sequence') == [('watch_events', 77)]
        cursor = db.execute("INSERT INTO watch_events(media_id,local_date,view_at) VALUES (1,'2025-12-03',104)")
        assert cursor.lastrowid == 78


def test_empty_legacy_without_optional_objects_and_version_marker():
    with closing(_open(V1, autocommit=True)) as db, closing(_open(SCHEMA)) as fresh:
        db.executescript('DROP TABLE llm_usage; DROP INDEX idx_watch_date; DROP INDEX idx_vocab_dim;')
        steps.upgrade(db, 1)
        assert _layout(db) == _layout(fresh)
        assert not _rows(db, 'SELECT * FROM sqlite_sequence')
        assert not _rows(db, 'SELECT * FROM media_items')
        assert _rows(db, "SELECT value FROM meta WHERE key='schema_version'") == [('3',)]


def test_checksum_stable_across_contents_and_start_versions():
    with closing(_open(V1, 1)) as a, closing(_open(V2, 2)) as b:
        _seed(a)
        steps.upgrade(a, 1)
        steps.upgrade(b, 2)
        sql = 'SELECT checksum FROM schema_migrations WHERE version=3'
        assert _rows(a, sql) == _rows(b, sql)


@pytest.mark.parametrize('invalid', [None, '', ' \t\n', '\u3000', b'not-text', 'A\0B'])
def test_invalid_identifier_rolls_back_the_entire_chain(invalid):
    with closing(_open(V1, 1)) as db:
        _seed(db)
        db.execute('INSERT INTO video_meta(bvid) VALUES (?)', (invalid,))
        db.commit()
        layout = _layout(db)
        with pytest.raises((sqlite3.Error, ValueError)):
            steps.upgrade(db, 1)
        assert not db.in_transaction and _layout(db) == layout
        assert _rows(db, 'SELECT bvid FROM video_meta ORDER BY rowid DESC LIMIT 1') == [(invalid,)]
        assert _rows(db, "SELECT value FROM meta WHERE key='schema_version'") == [('1',)]
        assert _rows(db, 'SELECT * FROM sqlite_sequence') == [('watch_events', 77)]


@pytest.mark.parametrize('damage', [
    "UPDATE transcripts SET text='changed' WHERE rowid=1",
    "UPDATE transcripts SET media_id=(SELECT id FROM media_items WHERE external_id='meta-only') WHERE rowid=1",
    'DELETE FROM transcripts WHERE rowid=1',
    "INSERT INTO media_items(platform,external_id,part_id) VALUES ('bilibili','ghost','')",
])
def test_internal_verifier_catches_corruption_and_rolls_back(monkeypatch, damage):
    copy = steps._copy_table

    def inject(db, table):
        copy(db, table)
        if table == 'transcripts':
            db.execute(damage)

    monkeypatch.setattr(steps, '_copy_table', inject)
    with closing(_open(V2, 2)) as db:
        _seed(db)
        before = _layout(db)
        with pytest.raises(ValueError):
            steps.upgrade(db, 2)
        assert not db.in_transaction and _layout(db) == before
        assert _rows(db, 'SELECT text FROM transcripts ORDER BY rowid') == [('字幕',), ('无元数据',)]


@pytest.mark.parametrize('version', [0, 4, -1, '1', True])
def test_unknown_version_does_not_write(version):
    with closing(_open(V2)) as db:
        with pytest.raises(ValueError):
            steps.upgrade(db, version)
        assert db.total_changes == 0 and not db.in_transaction
