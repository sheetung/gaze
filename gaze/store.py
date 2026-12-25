"""SQLite 持久层。

设计原则
--------
* **幂等**：抓取是 upsert，重跑同一天不会产生重复记录。
* **可断点续跑**：每条视频的状态机（pending → fetched → transcribed →
  summarized / skipped / failed）落在库里，中断后 ``gaze run`` 只补未完成的部分。
* **原始证据留存**：字幕文本、关键帧描述都存在本地，便于事后复核、换模型重跑，
  也满足“日报内容可追溯到原始素材”的要求。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable, Iterator, Sequence

from . import account_owner
from .core.media import MediaIdentity
from .storage.manager import open_database
from .storage.schema import SCHEMA_VERSION as SCHEMA_VERSION

# 字符串沿用原 API 中的未指定分集 B 站视频；其它媒体始终用完整标识。
MediaKey = str | MediaIdentity
_SQL_IN_CHUNK = 500


def _identity(key: MediaKey) -> tuple[str, str, str]:
    if isinstance(key, str):
        return 'bilibili', key, ''
    return key.platform, key.external_id, key.part_id


def _media_key(row: sqlite3.Row) -> MediaKey:
    if row['platform'] == 'bilibili' and not row['part_id']:
        return row['external_id']
    return MediaIdentity(row['platform'], row['external_id'], row['part_id'])


def _write_media_id(cur: sqlite3.Cursor, key: MediaKey) -> int:
    """Only called within a write transaction; failed writes also undo identity creation."""
    identity = _identity(key)
    cur.execute('INSERT INTO media_items(platform, external_id, part_id) VALUES (?,?,?) '
                'ON CONFLICT(platform, external_id, part_id) DO NOTHING', identity)
    if cur.rowcount:
        return cur.lastrowid
    return cur.execute('SELECT id FROM media_items WHERE platform=? AND external_id=? AND part_id=?',
                       identity).fetchone()[0]


@dataclass
class WatchEvent:
    bvid: MediaKey
    aid: int | None
    title: str
    up_name: str
    up_mid: int | None
    cover_url: str
    duration: int
    video_time: int
    view_at: int
    local_date: str
    progress: int = 0
    event_type: str = "archive"
    raw: dict[str, Any] | None = None

    @property
    def watched_seconds(self) -> int:
        """实际观看时长（秒）。

        B 站历史记录的语义：``progress`` >= 0 表示已播放到的秒数，``-1`` 表示看完；
        ``duration`` 是视频总时长。``video_time`` 由 ``history_item_to_event``
        统一换算过（看完即等于总时长）。

        拿不到可靠数值时**返回 0**，而不是按总时长拍脑袋估一半——宁可低估，
        也不要让“点开 3 秒就划走”变成“看了半集”。
        """
        if isinstance(self.video_time, int) and self.video_time > 0:
            return min(self.video_time, self.duration) if self.duration else self.video_time
        if isinstance(self.progress, int) and self.progress > 0:
            return min(self.progress, self.duration) if self.duration else self.progress
        return 0

    @property
    def url(self) -> str:
        platform, external_id, _ = _identity(self.bvid)
        return f"https://www.bilibili.com/video/{external_id}" if platform == 'bilibili' else ''


class Store:
    """线程安全的 SQLite 封装（WAL 模式，写入串行化）。"""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._conn = open_database(self.path)

    # ------------------------------------------------------------------ 基础
    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # ---------------- meta ---
    def get_meta(self, key: str) -> str | None:
        """读 meta 表里的键；不存在返回 None（定时任务的去重标记等）。"""
        with self._cursor() as cur:
            row = cur.execute("SELECT value FROM meta WHERE key = ?", (str(key),)).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        if str(key) == account_owner.KEY:
            raise account_owner.AccountError()
        with self._cursor() as cur:
            cur.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        (str(key), str(value)))

    def _media_row(self, table: str, key: MediaKey) -> sqlite3.Row | None:
        # The table name is a fixed call-site literal. Reads never create media rows.
        with self._lock:
            return self._conn.execute(
                "SELECT d.*, m.platform, m.external_id, m.part_id FROM media_items m "
                f"JOIN {table} d ON d.media_id=m.id "
                "WHERE m.platform=? AND m.external_id=? AND m.part_id=?", _identity(key)
            ).fetchone()

    def _media_rows(self, table: str, keys: Sequence[MediaKey]) -> Iterator[tuple[MediaKey, sqlite3.Row]]:
        # Preserve caller keys (including both aliases of the same item). Four
        # parameters per row; stay below SQLite's historical limit of 999.
        with self._lock:
            for chunk in _chunked(list(dict.fromkeys(keys)), size=200):
                values = ','.join('(?,?,?,?)' for _ in chunk)
                args = [v for i, key in enumerate(chunk) for v in (i, *_identity(key))]
                rows = self._conn.execute(
                    f"WITH wanted(pos, platform, external_id, part_id) AS (VALUES {values}) "
                    "SELECT w.pos, m.platform, m.external_id, m.part_id, d.* FROM wanted w "
                    "JOIN media_items m USING (platform, external_id, part_id) "
                    f"JOIN {table} d ON d.media_id=m.id", args
                )
                for row in rows:
                    yield chunk[row['pos']], row

    @contextmanager
    def _cursor(self) -> Iterator[sqlite3.Cursor]:
        with self._lock:
            cur = self._conn.cursor()
            try:
                yield cur
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
            finally:
                cur.close()

    # ------------------------------------------------------------- watch 事件
    def upsert_events(self, events: Iterable[WatchEvent], *, owner_uid: int | None = None) -> int:
        now = int(time.time())
        changed = 0
        with self._cursor() as cur:
            # Serialize the first claim with all event/media writes, including
            # callers using a different SQLite connection or another process.
            cur.execute('BEGIN IMMEDIATE')
            if owner_uid is not None:
                account_owner._bind_in_transaction(cur, owner_uid)
            elif account_owner._owner(cur) is not None:
                raise account_owner.AccountError()
            for ev in events:
                cur.execute(
                    """
                    INSERT INTO watch_events
                        (media_id, aid, title, up_name, up_mid, cover_url, duration,
                         video_time, view_at, local_date, progress, event_type,
                         raw_json, fetched_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT (media_id, view_at) DO UPDATE SET
                        title=excluded.title,
                        up_name=excluded.up_name,
                        duration=excluded.duration,
                        video_time=MAX(watch_events.video_time, excluded.video_time),
                        progress=excluded.progress,
                        local_date=excluded.local_date,
                        raw_json=excluded.raw_json,
                        fetched_at=excluded.fetched_at
                    """,
                    (
                        _write_media_id(cur, ev.bvid), ev.aid, ev.title, ev.up_name, ev.up_mid, ev.cover_url,
                        ev.duration, ev.video_time, ev.view_at, ev.local_date,
                        ev.progress, ev.event_type,
                        json.dumps(ev.raw, ensure_ascii=False) if ev.raw else None, now,
                    ),
                )
                changed += cur.rowcount
        return changed

    def events_for_date(self, local_date: str) -> list[WatchEvent]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT w.*, m.platform, m.external_id, m.part_id "
                "FROM watch_events w JOIN media_items m ON m.id=w.media_id "
                "WHERE w.local_date = ? ORDER BY w.view_at ASC",
                (local_date,),
            ).fetchall()
        return [self._row_to_event(r) for r in rows]

    def stats_between(self, date_from: str, date_to: str) -> dict[str, Any]:
        """按日期区间（闭区间）汇总：逐日条数、时长、已总结数。

        只做一次分组查询，避免按天逐条拉事件；空区间返回空列表。
        """
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT local_date AS d, COUNT(*) AS n,
                       COALESCE(SUM(CASE
                           WHEN video_time > 0 THEN MIN(video_time, COALESCE(NULLIF(duration, 0), video_time))
                           WHEN progress > 0 THEN MIN(progress, COALESCE(NULLIF(duration, 0), progress))
                           ELSE 0 END), 0) AS secs
                FROM watch_events
                WHERE local_date BETWEEN ? AND ?
                GROUP BY local_date
                ORDER BY local_date ASC
                """,
                (date_from, date_to),
            ).fetchall()
            done_rows = self._conn.execute(
                """
                SELECT w.local_date AS d, COUNT(*) AS done
                FROM watch_events w
                JOIN video_digests v ON v.media_id = w.media_id
                WHERE w.local_date BETWEEN ? AND ? AND v.status = 'done'
                GROUP BY w.local_date
                """,
                (date_from, date_to),
            ).fetchall()
            digest_rows = self._conn.execute(
                """
                SELECT local_date AS d FROM daily_digests
                WHERE local_date BETWEEN ? AND ? AND COALESCE(overview_md, '') <> ''
                """,
                (date_from, date_to),
            ).fetchall()
        done = {r["d"]: r["done"] for r in done_rows}
        has_digest = {r["d"] for r in digest_rows}
        out = []
        for row in rows:
            d = row["d"]
            out.append({
                "date": d,
                "videos": row["n"],
                "minutes": round((row["secs"] or 0) / 60, 1),
                "summarized": int(done.get(d, 0)),
                "has_digest": d in has_digest,
            })
        return {
            "date_from": date_from,
            "date_to": date_to,
            "dates": out,
            "days_with_data": len(out),
            "videos": sum(x["videos"] for x in out),
            "minutes": round(sum(x["minutes"] for x in out), 1),
        }

    def dates_with_events(self, limit: int = 30) -> list[str]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT local_date, COUNT(*) AS n FROM watch_events "
                "GROUP BY local_date ORDER BY local_date DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [r["local_date"] for r in rows]

    @staticmethod
    def _row_to_event(row: sqlite3.Row) -> WatchEvent:
        raw = None
        if row["raw_json"]:
            try:
                raw = json.loads(row["raw_json"])
            except json.JSONDecodeError:
                raw = None
        return WatchEvent(
            bvid=_media_key(row), aid=row["aid"], title=row["title"] or "",
            up_name=row["up_name"] or "", up_mid=row["up_mid"],
            cover_url=row["cover_url"] or "", duration=row["duration"] or 0,
            video_time=row["video_time"] or 0, view_at=row["view_at"] or 0,
            local_date=row["local_date"], progress=row["progress"] or 0,
            event_type=row["event_type"] or "archive", raw=raw,
        )

    # ------------------------------------------------------------- video_meta
    def save_video_meta(self, bvid: MediaKey, meta: dict[str, Any]) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO video_meta
                    (media_id, aid, title, up_mid, up_name, cover_url, duration, pubdate,
                     desc, tags_json, category, stat_json, pages_json, fetched_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (media_id) DO UPDATE SET
                    aid=excluded.aid, title=excluded.title, up_mid=excluded.up_mid,
                    up_name=excluded.up_name, cover_url=excluded.cover_url,
                    duration=excluded.duration, pubdate=excluded.pubdate,
                    desc=excluded.desc, tags_json=excluded.tags_json,
                    category=excluded.category, stat_json=excluded.stat_json,
                    pages_json=excluded.pages_json, fetched_at=excluded.fetched_at
                """,
                (
                    _write_media_id(cur, bvid), meta.get("aid"), meta.get("title"), meta.get("up_mid"),
                    meta.get("up_name"), meta.get("cover_url"), meta.get("duration") or 0,
                    meta.get("pubdate"), meta.get("desc"),
                    json.dumps(meta.get("tags") or [], ensure_ascii=False),
                    meta.get("category"),
                    json.dumps(meta.get("stat") or {}, ensure_ascii=False),
                    json.dumps(meta.get("pages") or [], ensure_ascii=False),
                    int(time.time()),
                ),
            )

    def get_video_meta(self, bvid: MediaKey) -> dict[str, Any] | None:
        row = self._media_row("video_meta", bvid)
        if row is None:
            return None
        return {
            "bvid": _media_key(row), "aid": row["aid"], "title": row["title"],
            "up_mid": row["up_mid"], "up_name": row["up_name"],
            "cover_url": row["cover_url"], "duration": row["duration"] or 0,
            "pubdate": row["pubdate"], "desc": row["desc"] or "",
            "tags": _json_load(row["tags_json"], []),
            "category": row["category"], "stat": _json_load(row["stat_json"], {}),
            "pages": _json_load(row["pages_json"], []),
        }

    # ------------------------------------------------------------- transcript
    def save_transcript(
        self, bvid: MediaKey, *, source: str, language: str, text: str,
        segments: Sequence[dict[str, Any]] | None = None,
        coverage: float = 0.0, notes: str = "",
    ) -> None:
        segments = list(segments or [])
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO transcripts
                    (media_id, source, language, chars, coverage, text, segments_json,
                     notes, created_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT (media_id) DO UPDATE SET
                    source=excluded.source, language=excluded.language,
                    chars=excluded.chars, coverage=excluded.coverage,
                    text=excluded.text, segments_json=excluded.segments_json,
                    notes=excluded.notes, created_at=excluded.created_at
                """,
                (
                    _write_media_id(cur, bvid), source, language, len(text or ""), float(coverage),
                    text or "", json.dumps(segments, ensure_ascii=False), notes,
                    int(time.time()),
                ),
            )

    def get_transcript(self, bvid: MediaKey) -> dict[str, Any] | None:
        row = self._media_row("transcripts", bvid)
        if row is None:
            return None
        return {
            "bvid": _media_key(row), "source": row["source"], "language": row["language"],
            "chars": row["chars"], "coverage": row["coverage"],
            "text": row["text"] or "", "segments": _json_load(row["segments_json"], []),
            "notes": row["notes"] or "",
        }

    # ------------------------------------------------------------ frame_notes
    def save_frame_notes(
        self, bvid: MediaKey, *, model: str, frames: Sequence[dict[str, Any]], summary: str
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO frame_notes (media_id, model, frames_json, summary, created_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT (media_id) DO UPDATE SET
                    model=excluded.model, frames_json=excluded.frames_json,
                    summary=excluded.summary, created_at=excluded.created_at
                """,
                (_write_media_id(cur, bvid), model, json.dumps(list(frames), ensure_ascii=False),
                 summary, int(time.time())),
            )

    def get_frame_notes(self, bvid: MediaKey) -> dict[str, Any] | None:
        row = self._media_row("frame_notes", bvid)
        if row is None:
            return None
        return {
            "bvid": _media_key(row), "model": row["model"],
            "frames": _json_load(row["frames_json"], []),
            "summary": row["summary"] or "",
        }

    # ------------------------------------------------------------ video_digests
    def save_video_digest(self, bvid: MediaKey, payload: dict[str, Any]) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO video_digests
                  (media_id, status, one_liner, summary, key_points_json, tags_json,
                   category, quality_score, sentiment, action_items_json, ads_json,
                   visual_json, chapters_json, watch_minutes, token_usage_json,
                   error, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (media_id) DO UPDATE SET
                  status=excluded.status, one_liner=excluded.one_liner,
                  summary=excluded.summary,
                  key_points_json=excluded.key_points_json,
                  tags_json=excluded.tags_json, category=excluded.category,
                  quality_score=excluded.quality_score,
                  sentiment=excluded.sentiment,
                  action_items_json=excluded.action_items_json,
                  ads_json=excluded.ads_json, visual_json=excluded.visual_json,
                  chapters_json=excluded.chapters_json,
                  watch_minutes=excluded.watch_minutes,
                  token_usage_json=excluded.token_usage_json,
                  error=excluded.error, updated_at=excluded.updated_at
                """,
                (
                    _write_media_id(cur, bvid), payload.get("status") or "pending",
                    payload.get("one_liner") or "",
                    payload.get("summary") or "",
                    json.dumps(payload.get("key_points") or [], ensure_ascii=False),
                    json.dumps(payload.get("tags") or [], ensure_ascii=False),
                    payload.get("category") or "",
                    payload.get("quality_score"),
                    payload.get("sentiment") or "",
                    json.dumps(payload.get("action_items") or [], ensure_ascii=False),
                    json.dumps(payload.get("ads") or [], ensure_ascii=False),
                    json.dumps(payload.get("visual") or {}, ensure_ascii=False),
                    json.dumps(payload.get("chapters") or [], ensure_ascii=False),
                    float(payload.get("watch_minutes") or 0.0),
                    json.dumps(payload.get("token_usage") or {}, ensure_ascii=False),
                    payload.get("error") or "",
                    int(time.time()),
                ),
            )

    def get_video_digest(self, bvid: MediaKey) -> dict[str, Any] | None:
        row = self._media_row("video_digests", bvid)
        return self._row_to_digest(row) if row else None

    @staticmethod
    def _row_to_digest(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "bvid": _media_key(row), "status": row["status"],
            "one_liner": row["one_liner"] or "", "summary": row["summary"] or "",
            "key_points": _json_load(row["key_points_json"], []),
            "tags": _json_load(row["tags_json"], []),
            "category": row["category"] or "",
            "quality_score": row["quality_score"],
            "sentiment": row["sentiment"] or "",
            "action_items": _json_load(row["action_items_json"], []),
            "ads": _json_load(row["ads_json"], []),
            "visual": _json_load(row["visual_json"], {}),
            "chapters": _json_load(row["chapters_json"], []),
            "watch_minutes": row["watch_minutes"] or 0.0,
            "token_usage": _json_load(row["token_usage_json"], {}),
            "error": row["error"] or "",
        }

    def digests_for_bvids(self, bvids: Sequence[MediaKey]) -> dict[MediaKey, dict[str, Any]]:
        return {key: self._row_to_digest(row) for key, row in self._media_rows('video_digests', bvids)}

    def recent_digest_tags(self, days: int, before_date: str) -> list[dict[str, Any]]:
        """跨日趋势：返回窗口内每日的标签/时长聚合（供 LLM 做趋势对比）。

        不能直接 ``GROUP BY local_date`` 后又 ``SELECT tags_json``——分组后每行
        只会随机挑一条明细的标签，其它视频的标签会整个丢掉。这里先取明细行，
        再在 Python 里按日聚合、标签去重合并。
        """
        limit = max(1, days)
        with self._lock:
            date_rows = self._conn.execute(
                "SELECT DISTINCT local_date AS d FROM watch_events "
                "WHERE local_date < ? ORDER BY local_date DESC LIMIT ?",
                (before_date, limit),
            ).fetchall()
            dates = [r["d"] for r in date_rows]
            if not dates:
                return []
            rows: list[sqlite3.Row] = []
            for chunk in _chunked(dates):
                placeholders = ",".join("?" for _ in chunk)
                rows.extend(
                    self._conn.execute(
                        f"""
                        SELECT w.local_date AS d, w.media_id,
                               w.video_time AS video_time, v.tags_json AS tags_json
                        FROM watch_events w
                        LEFT JOIN video_digests v ON v.media_id = w.media_id
                        WHERE w.local_date IN ({placeholders})
                        """,
                        tuple(chunk),
                    ).fetchall()
                )
        per_date: dict[str, dict[str, Any]] = {}
        seen_media: dict[str, set[int]] = {}
        seen_tags: dict[str, set[str]] = {}
        for row in rows:
            d = row["d"]
            bucket = per_date.setdefault(
                d, {"date": d, "seconds": 0, "videos": 0, "tags": []}
            )
            bucket["seconds"] += row["video_time"] or 0
            media_id = row["media_id"]
            if media_id not in seen_media.setdefault(d, set()):
                seen_media[d].add(media_id)
                bucket["videos"] += 1
            for tag in _json_load(row["tags_json"], []) or []:
                if tag not in seen_tags.setdefault(d, set()):
                    seen_tags[d].add(tag)
                    bucket["tags"].append(tag)
        return [per_date[d] for d in dates if d in per_date]

    # ------------------------------------------------------------- video_tags
    def save_video_tags(self, bvid: MediaKey, payload: dict[str, Any]) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO video_tags
                    (media_id, domain, domain_confidence, format, format_confidence,
                     intent, depth, topics_json, source, rule_hint_json, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (media_id) DO UPDATE SET
                    domain=excluded.domain,
                    domain_confidence=excluded.domain_confidence,
                    format=excluded.format,
                    format_confidence=excluded.format_confidence,
                    intent=excluded.intent,
                    depth=excluded.depth,
                    topics_json=excluded.topics_json,
                    source=excluded.source,
                    rule_hint_json=excluded.rule_hint_json,
                    updated_at=excluded.updated_at
                """,
                (
                    _write_media_id(cur, bvid), payload.get("domain"),
                    float(payload.get("domain_confidence") or 0.0),
                    payload.get("format"),
                    float(payload.get("format_confidence") or 0.0),
                    payload.get("intent"), payload.get("depth"),
                    json.dumps(payload.get("topics") or [], ensure_ascii=False),
                    payload.get("source") or "rule",
                    json.dumps(payload.get("rule_hint") or {}, ensure_ascii=False),
                    int(time.time()),
                ),
            )

    def get_video_tags(self, bvid: MediaKey) -> dict[str, Any] | None:
        row = self._media_row("video_tags", bvid)
        return self._row_to_tags(row) if row else None

    def tags_for_bvids(self, bvids: Sequence[MediaKey]) -> dict[MediaKey, dict[str, Any]]:
        return {key: self._row_to_tags(row) for key, row in self._media_rows('video_tags', bvids)}

    def tag_rows_for_dates(self, dates: Sequence[str]) -> list[dict[str, Any]]:
        """取一组日期内所有观看事件的标签 + 时长，用于画像聚合。"""
        if not dates:
            return []
        unique = list(dict.fromkeys(dates))
        rows: list[sqlite3.Row] = []
        with self._lock:
            for chunk in _chunked(unique):
                placeholders = ",".join("?" for _ in chunk)
                rows.extend(
                    self._conn.execute(
                        f"""
                        SELECT w.local_date AS d, m.platform, m.external_id, m.part_id,
                               w.view_at, w.duration, w.video_time,
                               w.progress, w.title, w.up_name, t.domain, t.format, t.intent, t.depth,
                               t.topics_json, t.domain_confidence
                        FROM watch_events w
                        JOIN media_items m ON m.id=w.media_id
                        LEFT JOIN video_tags t ON t.media_id = w.media_id
                        WHERE w.local_date IN ({placeholders})
                        """,
                        tuple(chunk),
                    ).fetchall()
                )
        out = []
        for row in rows:
            out.append({
                "date": row["d"], "bvid": _media_key(row), "title": row["title"],
                "up_name": row["up_name"] or "",
                "view_at": row["view_at"] or 0,
                "duration": row["duration"] or 0,
                "video_time": row["video_time"] or 0,
                "progress": row["progress"] or 0,
                "domain": row["domain"], "format": row["format"],
                "intent": row["intent"], "depth": row["depth"],
                "topics": _json_load(row["topics_json"], []),
                "confidence": row["domain_confidence"] or 0.0,
            })
        return out

    # ------------------------------------------------------------- tag_vocab
    def vocab_rows(self, dimension: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if dimension:
                rows = self._conn.execute(
                    "SELECT * FROM tag_vocab WHERE dimension = ? "
                    "ORDER BY usage DESC, created_at ASC",
                    (dimension,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM tag_vocab ORDER BY dimension, usage DESC"
                ).fetchall()
        return [dict(row) for row in rows]

    def vocab_label_map(self, dimension: str) -> dict[str, str]:
        return {r["key"]: r["label"] for r in self.vocab_rows(dimension)}

    def vocabulary_counts(self) -> dict[str, int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT dimension, COUNT(*) AS n FROM tag_vocab GROUP BY dimension"
            ).fetchall()
        return {r["dimension"]: r["n"] for r in rows}

    def add_vocab_term(self, dimension: str, key: str, label: str,
                       *, source: str = "ai") -> None:
        now = int(time.time())
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO tag_vocab
                    (dimension, key, label, usage, source, created_at, last_used_at)
                VALUES (?,?,?,0,?,?,?)
                ON CONFLICT (dimension, key) DO UPDATE SET
                    label = excluded.label
                """,
                (dimension, key, label, source, now, now),
            )

    def touch_vocab(self, dimension: str, key: str) -> None:
        with self._cursor() as cur:
            cur.execute(
                "UPDATE tag_vocab SET usage = usage + 1, last_used_at = ? "
                "WHERE dimension = ? AND key = ?",
                (int(time.time()), dimension, key),
            )

    @staticmethod
    def _row_to_tags(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "bvid": _media_key(row),
            "domain": row["domain"] or "other",
            "domain_confidence": row["domain_confidence"] or 0.0,
            "format": row["format"] or "other",
            "format_confidence": row["format_confidence"] or 0.0,
            "intent": row["intent"] or "info",
            "depth": row["depth"] or "medium",
            "topics": _json_load(row["topics_json"], []),
            "source": row["source"] or "rule",
            "rule_hint": _json_load(row["rule_hint_json"], {}),
        }

    # ------------------------------------------------------------ daily_digests
    def save_daily_digest(self, local_date: str, payload: dict[str, Any]) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO daily_digests
                    (local_date, status, stats_json, overview_md, themes_json,
                     insights_json, trends_json, token_usage_json, error, generated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (local_date) DO UPDATE SET
                    status=excluded.status, stats_json=excluded.stats_json,
                    overview_md=excluded.overview_md, themes_json=excluded.themes_json,
                    insights_json=excluded.insights_json, trends_json=excluded.trends_json,
                    token_usage_json=excluded.token_usage_json, error=excluded.error,
                    generated_at=excluded.generated_at
                """,
                (
                    local_date, payload.get("status") or "done",
                    json.dumps(payload.get("stats") or {}, ensure_ascii=False),
                    payload.get("overview_md") or "",
                    json.dumps(payload.get("themes") or [], ensure_ascii=False),
                    json.dumps(payload.get("insights") or [], ensure_ascii=False),
                    json.dumps(payload.get("trends") or {}, ensure_ascii=False),
                    json.dumps(payload.get("token_usage") or {}, ensure_ascii=False),
                    payload.get("error") or "",
                    int(time.time()),
                ),
            )

    def get_daily_digest(self, local_date: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM daily_digests WHERE local_date = ?", (local_date,)
            ).fetchone()
        if row is None:
            return None
        return {
            "local_date": row["local_date"], "status": row["status"],
            "stats": _json_load(row["stats_json"], {}),
            "overview_md": row["overview_md"] or "",
            "themes": _json_load(row["themes_json"], []),
            "insights": _json_load(row["insights_json"], []),
            "trends": _json_load(row["trends_json"], {}),
            "token_usage": _json_load(row["token_usage_json"], {}),
            "error": row["error"] or "",
        }

    # -------------------------------------------------------------- llm_usage
    def record_llm_usage(
        self,
        *,
        local_date: str,
        model: str,
        stage: str = "llm",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        total_tokens: int = 0,
        duration_ms: int = 0,
        retries: int = 0,
    ) -> None:
        p = max(0, int(prompt_tokens or 0))
        c = max(0, int(completion_tokens or 0))
        t = max(0, int(total_tokens or (p + c)))
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO llm_usage
                    (created_at, local_date, model, stage, prompt_tokens,
                     completion_tokens, total_tokens, duration_ms, retries)
                VALUES (?,?,?,?,?,?,?,?,?)
                """,
                (
                    int(time.time()),
                    str(local_date or ""),
                    str(model or "unknown"),
                    str(stage or "llm"),
                    p,
                    c,
                    t,
                    max(0, int(duration_ms or 0)),
                    max(0, int(retries or 0)),
                ),
            )

    def llm_usage_summary(self, today: str, *, days: int = 14) -> dict[str, Any]:
        from datetime import datetime, timedelta

        days = max(1, min(90, int(days or 14)))
        try:
            ref_dt = datetime.strptime(today, "%Y-%m-%d")
        except ValueError:
            ref_dt = datetime.now()
            today = ref_dt.strftime("%Y-%m-%d")
        d7_start = (ref_dt - timedelta(days=6)).strftime("%Y-%m-%d")
        recent_start = (ref_dt - timedelta(days=days - 1)).strftime("%Y-%m-%d")

        def _pack(row: sqlite3.Row | None) -> dict[str, int]:
            if row is None:
                return {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
            return {
                "calls": int(row["calls"] or 0),
                "prompt_tokens": int(row["prompt_tokens"] or 0),
                "completion_tokens": int(row["completion_tokens"] or 0),
                "total_tokens": int(row["total_tokens"] or 0),
            }

        agg_cols = (
            "COUNT(*) AS calls, "
            "COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens, "
            "COALESCE(SUM(completion_tokens), 0) AS completion_tokens, "
            "COALESCE(SUM(total_tokens), 0) AS total_tokens"
        )
        with self._lock:
            today_row = self._conn.execute(
                f"SELECT {agg_cols} FROM llm_usage WHERE local_date = ?",
                (today,),
            ).fetchone()
            days7_row = self._conn.execute(
                f"SELECT {agg_cols} FROM llm_usage WHERE local_date >= ? AND local_date <= ?",
                (d7_start, today),
            ).fetchone()
            all_row = self._conn.execute(f"SELECT {agg_cols} FROM llm_usage").fetchone()
            model_rows = self._conn.execute(
                f"SELECT model, {agg_cols} FROM llm_usage "
                "GROUP BY model ORDER BY total_tokens DESC, calls DESC"
            ).fetchall()
            recent_rows = self._conn.execute(
                f"SELECT local_date AS date, {agg_cols} FROM llm_usage "
                "WHERE local_date >= ? AND local_date <= ? "
                "GROUP BY local_date ORDER BY local_date DESC",
                (recent_start, today),
            ).fetchall()

        return {
            "today": _pack(today_row),
            "days_7": _pack(days7_row),
            "all_time": _pack(all_row),
            "by_model": [
                {"model": r["model"], **_pack(r)} for r in model_rows
            ],
            "recent_days": [
                {"date": r["date"], **_pack(r)} for r in recent_rows
            ],
        }


def _chunked(seq: Sequence[Any], size: int = _SQL_IN_CHUNK) -> Iterator[list[Any]]:
    """把序列切成不超过 ``size`` 的块，用于 ``IN (?,?,...)`` 分批查询。"""
    items = list(seq)
    for start in range(0, len(items), size):
        yield items[start:start + size]


def _json_load(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default
