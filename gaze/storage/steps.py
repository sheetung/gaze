"""Upgrade a validated, offline SQLite working copy. No live files or network I/O."""
from __future__ import annotations

import hashlib
import sqlite3
import time

from .. import __version__
from .schema import SCHEMA, SCHEMA_VERSION


_TABLES = ('watch_events', 'video_meta', 'transcripts', 'frame_notes', 'video_digests', 'video_tags')
_IDS = ' UNION '.join(f'SELECT bvid FROM _v2_{table}' for table in _TABLES)
_ADD_CHAPTERS = 'ALTER TABLE video_digests ADD COLUMN chapters_json TEXT'


def _add_chapters(db: sqlite3.Connection) -> None:
    # Some V1 installs had already received this column via the old startup patch.
    if not any(row[1] == 'chapters_json' for row in db.execute('PRAGMA table_info(video_digests)')):
        db.execute(_ADD_CHAPTERS)


def _create_target(db: sqlite3.Connection) -> None:
    # executescript() implicitly commits a pending transaction on legacy sqlite3.
    # Execute only the shipped statements, leaving the four unchanged tables in place.
    pending = ''
    for line in SCHEMA.splitlines(keepends=True):
        pending += line
        if sqlite3.complete_statement(pending):
            db.execute(pending)
            pending = ''
    if pending.strip():
        raise ValueError('迁移目标结构不完整')


def _copy_table(db: sqlite3.Connection, table: str) -> None:
    # Column names come exclusively from the newly created canonical table. Keep
    # rowids even in tables with TEXT primary keys to preserve existing tie breaks.
    old = '_v2_' + table
    fields = [r[1] for r in db.execute(f'PRAGMA table_info({table})') if r[1] != 'media_id']
    legacy = {r[1] for r in db.execute(f'PRAGMA table_info({old})')}
    if legacy != {'bvid', *fields}:
        raise ValueError(f'{table} 旧表字段不完整或存在未迁移字段')
    if table != 'watch_events':  # event_id already aliases rowid
        fields.insert(0, 'rowid')
    columns = ', '.join(fields)
    values = ', '.join(f's.{field}' for field in fields)
    db.execute(f'''INSERT INTO {table} (media_id, {columns})
                   SELECT m.id, {values} FROM {old} AS s JOIN media_items AS m
                     ON m.platform='bilibili' AND m.external_id=s.bvid AND m.part_id='' ''')


def _verify_table(db: sqlite3.Connection, table: str) -> None:
    # Independent reverse lookup: old rowid -> new rowid -> original external ID.
    # A one-to-one match for every row plus equal cardinality excludes extras too.
    old = '_v2_' + table
    counts = db.execute(f'SELECT (SELECT count(*) FROM {old}), (SELECT count(*) FROM {table})').fetchone()
    if counts[0] != counts[1]:
        raise ValueError(f'{table} 迁移前后行数不一致')
    diffs = ['n.rowid IS NULL', 'm.external_id IS NOT s.bvid']
    for row in db.execute(f'PRAGMA table_info({table})'):
        name = row[1]
        if name != 'media_id':
            diffs.extend((f'n.{name} IS NOT s.{name}', f'typeof(n.{name}) != typeof(s.{name})'))
    if db.execute(f'''SELECT 1 FROM {old} AS s LEFT JOIN {table} AS n ON s.rowid=n.rowid
                      LEFT JOIN media_items AS m ON m.id=n.media_id
                      WHERE {' OR '.join(diffs)} LIMIT 1''').fetchone():
        raise ValueError(f'{table} 媒体关联或字段校验失败')


def _verify_statistics(db: sqlite3.Connection) -> None:
    # Compare actual daily aggregates, including the join used for completed summaries.
    sql = '''SELECT w.local_date, count(*), count(DISTINCT w.{key}),
                    sum(CASE WHEN w.video_time > 0 THEN min(w.video_time, coalesce(nullif(w.duration,0),w.video_time))
                             WHEN w.progress > 0 THEN min(w.progress, coalesce(nullif(w.duration,0),w.progress))
                             ELSE 0 END), count(CASE WHEN d.status='done' THEN 1 END)
             FROM {prefix}watch_events w LEFT JOIN {prefix}video_digests d ON d.{key}=w.{key}
             GROUP BY w.local_date'''
    old = sql.format(prefix='_v2_', key='bvid')
    new = sql.format(prefix='', key='media_id')
    if db.execute(f'{old} EXCEPT {new} LIMIT 1').fetchone():
        raise ValueError('每日观看统计与总结数校验失败')


def _media_ids(db: sqlite3.Connection) -> None:
    # ALTER TABLE renames autoindexes, but explicit index names remain occupied.
    for index in ('idx_watch_date', 'idx_watch_bvid', 'idx_watch_date_view', 'idx_tags_domain'):
        db.execute(f'DROP INDEX IF EXISTS {index}')
    for table in _TABLES:
        db.execute(f'ALTER TABLE {table} RENAME TO _v2_{table}')
    _create_target(db)
    db.execute(f'''INSERT INTO media_items(platform, external_id, part_id)
                   SELECT 'bilibili', bvid, '' FROM ({_IDS}) ORDER BY bvid''')
    for row in db.execute('SELECT external_id FROM media_items'):
        if not isinstance(row[0], str) or not row[0].strip() or '\x00' in row[0]:
            raise ValueError('旧数据库包含无效媒体标识')
    for table in _TABLES:
        _copy_table(db, table)

    # Restore the high-water mark including deleted events (and the empty-table case).
    db.execute("DELETE FROM sqlite_sequence WHERE name='watch_events'")
    db.execute("""INSERT INTO sqlite_sequence(name,seq)
                  SELECT 'watch_events',seq FROM sqlite_sequence WHERE name='_v2_watch_events'""")
    if db.execute(f'''SELECT 1 FROM media_items WHERE platform!='bilibili' OR part_id!=''
                      OR external_id NOT IN ({_IDS}) LIMIT 1''').fetchone():
        raise ValueError('存在无来源的媒体记录')
    for table in _TABLES:
        _verify_table(db, table)
    _verify_statistics(db)
    for table in _TABLES:
        db.execute(f'DROP TABLE _v2_{table}')
    if db.execute('PRAGMA foreign_key_check').fetchone():
        raise ValueError('迁移后的媒体外键校验失败')


# Stable migration descriptors: never hash user data, timing, or the app version.
# Freeze the V3 target DDL here when introducing the next schema version.
_STEPS = {
    1: ('add_chapters', _add_chapters, _ADD_CHAPTERS),
    2: ('unify_media_ids', _media_ids, 'bilibili:empty-part:keep-rowid:v1\n' + _IDS + '\n' + SCHEMA),
}


def upgrade(db: sqlite3.Connection, version: int) -> None:
    """Apply the registered chain atomically; caller validates layout before/after."""
    if type(version) is not int or not 1 <= version <= SCHEMA_VERSION:
        raise ValueError('不支持的数据库版本')
    if version == SCHEMA_VERSION:
        return
    history = []
    db.execute('BEGIN IMMEDIATE')
    try:
        for source in range(version, SCHEMA_VERSION):
            if source not in _STEPS:
                raise ValueError('缺少数据库迁移步骤')
            name, step, recipe = _STEPS[source]
            started = time.monotonic_ns()
            step(db)
            elapsed = (time.monotonic_ns() - started) // 1_000_000
            checksum = hashlib.sha256(f'{source}:{name}\n{recipe}'.encode()).hexdigest()
            history.append((source + 1, name, __version__, int(time.time()), elapsed, checksum))
        db.executemany('''INSERT INTO schema_migrations
                          (version,name,app_version,applied_at,duration_ms,checksum)
                          VALUES (?,?,?,?,?,?)''', history)
        db.execute("""INSERT INTO meta(key,value) VALUES ('schema_version',?)
                      ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (str(SCHEMA_VERSION),))
        db.execute('COMMIT')
    except BaseException:
        if db.in_transaction:
            db.execute('ROLLBACK')
        raise
