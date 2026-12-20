"""Schema 3 Store contracts. All tests use private, temporary databases."""
import sqlite3

import pytest

from gaze.core.media import MediaIdentity
from gaze.store import Store, WatchEvent


KEYS = ('sample', MediaIdentity('bilibili', 'sample', '2'), MediaIdentity('demo', 'sample'))
DAY = '2026-01-01'


def test_missing_reads_never_create_media(tmp_path):
    with Store(tmp_path / 'db') as store:
        for key in KEYS:
            for reader in (store.get_video_meta, store.get_transcript, store.get_frame_notes,
                           store.get_video_digest, store.get_video_tags):
                assert reader(key) is None
        assert store.digests_for_bvids(KEYS) == store.tags_for_bvids(KEYS) == {}
        with pytest.raises(TypeError):
            store.save_video_meta('broken', {'tags': [object()]})
        assert store._conn.execute('SELECT count(*) FROM media_items').fetchone()[0] == 0


def test_media_identity_round_trip_and_alias(tmp_path):
    alias = MediaIdentity('bilibili', 'sample')
    with Store(tmp_path / 'db') as store:
        for key, label in zip(KEYS, ('default', 'second', 'other')):
            store.save_video_meta(key, {'title': label})
            store.save_transcript(key, source='cc', language='zh', text=label)
            store.save_frame_notes(key, model='fixture', frames=[], summary=label)
            store.save_video_digest(key, {'summary': label, 'chapters': [label]})
            store.save_video_tags(key, {'topics': [label]})
        assert store.dates_with_events() == []
        assert store.get_video_meta(alias)['title'] == 'default'
        assert store.get_video_meta('sample')['bvid'] == 'sample'
        keys = [*KEYS, alias, 'absent', 'sample']
        digests, tags = store.digests_for_bvids(keys), store.tags_for_bvids(keys)
        assert set(digests) == set(tags) == {*KEYS, alias}
        assert digests['sample'] == digests[alias]
        for key, label in zip(KEYS, ('default', 'second', 'other')):
            assert store.get_video_meta(key)['title'] == label
            assert store.get_transcript(key)['text'] == label
            assert store.get_frame_notes(key)['summary'] == label
            assert digests[key] == store.get_video_digest(key)
            assert tags[key] == store.get_video_tags(key)
            assert digests[key]['bvid'] == tags[key]['bvid'] == key
            assert digests[key]['chapters'] == tags[key]['topics'] == [label]
        assert store._conn.execute('SELECT count(*) FROM media_items').fetchone()[0] == len(KEYS)
        with pytest.raises(sqlite3.IntegrityError):
            with store._cursor() as cur:
                cur.execute('DELETE FROM media_items')


def test_history_analytics_join_by_full_identity(tmp_path):
    with Store(tmp_path / 'db') as store:
        events = [WatchEvent(key, None, 'sample', 'creator', None, '', 60, 30, 10, DAY) for key in KEYS]
        store.upsert_events(events)
        store.upsert_events(events)
        store.save_video_digest('sample', {'status': 'done', 'tags': ['first']})
        store.save_video_digest(KEYS[1], {'status': 'partial', 'tags': ['second']})
        store.save_video_tags(KEYS[2], {'topics': ['other']})
        assert {ev.bvid for ev in store.events_for_date(DAY)} == set(KEYS)
        stats = store.stats_between(DAY, DAY)
        assert stats['videos'] == 3 and stats['minutes'] == 1.5
        assert stats['dates'][0]['summarized'] == 1
        group = store.recent_digest_tags(7, '2026-01-02')[0]
        assert group['videos'] == 3 and set(group['tags']) == {'first', 'second'}
        topics = {r['bvid']: r['topics'] for r in store.tag_rows_for_dates([DAY])}
        assert topics == {'sample': [], KEYS[1]: [], KEYS[2]: ['other']}
