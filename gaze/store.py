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

SCHEMA_VERSION = 2
# SQLite 默认上限约 999 个变量；IN (?,?,...) 超过它会直接报错。
# 统一按 500 分块，既留余量也避免不同 SQLite 编译选项的差异。
_SQL_IN_CHUNK = 500

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS watch_events (
    event_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    bvid       TEXT NOT NULL,
    aid        INTEGER,
    title      TEXT,
    up_name    TEXT,
    up_mid     INTEGER,
    cover_url  TEXT,
    duration   INTEGER DEFAULT 0,
    video_time INTEGER DEFAULT 0,   -- 视频内看到的位置（秒）
    view_at    INTEGER DEFAULT 0,   -- 观看时间（unix 秒）
    local_date TEXT NOT NULL,       -- 本地时区日期 YYYY-MM-DD
    progress   INTEGER DEFAULT 0,   -- B站给的进度 -1=未看完
    event_type TEXT DEFAULT 'archive',
    raw_json   TEXT,
    fetched_at INTEGER,
    UNIQUE (bvid, view_at)
);
CREATE INDEX IF NOT EXISTS idx_watch_date ON watch_events (local_date);
CREATE INDEX IF NOT EXISTS idx_watch_bvid ON watch_events (bvid);
CREATE INDEX IF NOT EXISTS idx_watch_date_view ON watch_events (local_date, view_at DESC);

CREATE TABLE IF NOT EXISTS video_meta (
    bvid        TEXT PRIMARY KEY,
    aid         INTEGER,
    title       TEXT,
    up_mid      INTEGER,
    up_name     TEXT,
    cover_url   TEXT,
    duration    INTEGER DEFAULT 0,
    pubdate     INTEGER,
    desc        TEXT,
    tags_json   TEXT,
    category    TEXT,
    stat_json   TEXT,
    pages_json  TEXT,
    fetched_at  INTEGER
);

CREATE TABLE IF NOT EXISTS transcripts (
    bvid        TEXT PRIMARY KEY,
    source      TEXT,            -- cc / ai / asr-local / asr-cloud / none
    language    TEXT,
    chars       INTEGER DEFAULT 0,
    coverage    REAL DEFAULT 0,  -- 字幕覆盖时长 / 视频时长
    text        TEXT,
    segments_json TEXT,          -- [{start,end,text}]
    notes       TEXT,
    created_at  INTEGER
);

CREATE TABLE IF NOT EXISTS frame_notes (
    bvid        TEXT PRIMARY KEY,
    model       TEXT,
    frames_json TEXT,            -- [{ts, keyframe_url, note}]
    summary     TEXT,
    created_at  INTEGER
);

CREATE TABLE IF NOT EXISTS video_digests (
    bvid          TEXT PRIMARY KEY,
    status        TEXT NOT NULL DEFAULT 'pending',
    -- pending / done / skipped / failed / partial
    one_liner     TEXT,
    summary       TEXT,          -- Markdown
    key_points_json TEXT,
    tags_json     TEXT,
    category      TEXT,
    quality_score REAL,
    sentiment     TEXT,
    action_items_json TEXT,
    ads_json      TEXT,          -- 画面或口播里识别出的广告/推广段落
    visual_json   TEXT,          -- 画面理解结论
    watch_minutes REAL DEFAULT 0,
    token_usage_json TEXT,
    error         TEXT,
    updated_at    INTEGER
);

CREATE TABLE IF NOT EXISTS video_tags (
    bvid               TEXT PRIMARY KEY,
    domain             TEXT,
    domain_confidence  REAL,
    format             TEXT,
    format_confidence  REAL,
    intent             TEXT,
    depth              TEXT,
    topics_json        TEXT,
    source             TEXT,      -- rule / llm / manual
    rule_hint_json     TEXT,      -- 规则初判，便于核对 LLM 结果
    updated_at         INTEGER
);
CREATE INDEX IF NOT EXISTS idx_tags_domain ON video_tags (domain);

CREATE TABLE IF NOT EXISTS tag_vocab (
    dimension   TEXT NOT NULL,   -- domain / format / intent / depth / topic
    key         TEXT NOT NULL,   -- 稳定主键，一旦生成不再改动
    label       TEXT NOT NULL,   -- 展示用中文名
    usage       INTEGER DEFAULT 0,
    source      TEXT DEFAULT 'seed',  -- seed / ai / manual
    created_at  INTEGER,
    last_used_at INTEGER,
    PRIMARY KEY (dimension, key)
);
CREATE INDEX IF NOT EXISTS idx_vocab_dim ON tag_vocab (dimension);

CREATE TABLE IF NOT EXISTS daily_digests (    local_date    TEXT PRIMARY KEY,
    status        TEXT NOT NULL DEFAULT 'pending',
    stats_json    TEXT,          -- 结构化统计（时长、分区、UP主、时段分布…）
    overview_md   TEXT,          -- 整体分析正文
    themes_json   TEXT,          -- 主题聚类
    insights_json TEXT,          -- 洞察 / 建议 / 值得回看
    trends_json   TEXT,          -- 跨日趋势对比
    token_usage_json TEXT,
    error         TEXT,
    generated_at  INTEGER
);

CREATE TABLE IF NOT EXISTS llm_usage (
    id                INTEGER PRIMARY KEY,
    created_at        INTEGER NOT NULL,
    local_date        TEXT NOT NULL,
    model             TEXT NOT NULL,
    stage             TEXT DEFAULT 'llm',
    prompt_tokens     INTEGER DEFAULT 0,
    completion_tokens INTEGER DEFAULT 0,
    total_tokens      INTEGER DEFAULT 0,
    duration_ms       INTEGER DEFAULT 0,
    retries           INTEGER DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_llm_usage_date ON llm_usage (local_date);
"""


@dataclass
class WatchEvent:
    bvid: str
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
        return f"https://www.bilibili.com/video/{self.bvid}"


_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[tuple[str, int, int]] = set()


class Store:
    """线程安全的 SQLite 封装（WAL 模式，写入串行化）。"""

    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=30.0)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            st = self.path.stat()
            db_key = (str(self.path.resolve()), st.st_dev, st.st_ino)
            with _INIT_LOCK:
                already_init = st.st_size > 0 and st.st_ino != 0 and db_key in _INITIALIZED_DBS
            if not already_init:
                self._conn.executescript(_SCHEMA)
                self._ensure_columns()
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
                self._conn.commit()
                st2 = self.path.stat()
                if st2.st_ino != 0:
                    with _INIT_LOCK:
                        _INITIALIZED_DBS.add((str(self.path.resolve()), st2.st_dev, st2.st_ino))

    # ------------------------------------------------------------------ 基础
    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def __enter__(self) -> "Store":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @classmethod
    def invalidate_init_cache(cls, path: Path | str) -> None:
        """恢复或外部替换数据库文件后失效建表缓存，确保下次打开时执行迁移。"""
        target = str(Path(path).resolve())
        with _INIT_LOCK:
            _INITIALIZED_DBS.difference_update(
                {entry for entry in _INITIALIZED_DBS if entry[0] == target}
            )

    # ---------------- meta ---
    def get_meta(self, key: str) -> str | None:
        """读 meta 表里的键；不存在返回 None（定时任务的去重标记等）。"""
        with self._cursor() as cur:
            row = cur.execute("SELECT value FROM meta WHERE key = ?", (str(key),)).fetchone()
        return str(row["value"]) if row is not None else None

    def set_meta(self, key: str, value: str) -> None:
        with self._cursor() as cur:
            cur.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        (str(key), str(value)))

    def _ensure_columns(self) -> None:
        """给老库补新增列（幂等）。

        注意：只要这里对表结构做了变更（新增列），就必须同时递增模块级
        :data:`SCHEMA_VERSION`，否则 ``meta.schema_version`` 与实际表结构会脱节，
        backup 的 schema 版本校验也会不一致。``chapters_json`` 是 v2 新增的列。
        """
        wanted = {
            "video_digests": {"chapters_json": "TEXT"},
        }
        cur = self._conn.cursor()
        try:
            for table, columns in wanted.items():
                existing = {
                    row["name"]
                    for row in cur.execute(f"PRAGMA table_info({table})").fetchall()
                }
                for name, ddl in columns.items():
                    if name not in existing:
                        cur.execute(f"ALTER TABLE {table} ADD COLUMN {name} {ddl}")
        finally:
            cur.close()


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
    def upsert_events(self, events: Iterable[WatchEvent]) -> int:
        now = int(time.time())
        changed = 0
        with self._cursor() as cur:
            for ev in events:
                cur.execute(
                    """
                    INSERT INTO watch_events
                        (bvid, aid, title, up_name, up_mid, cover_url, duration,
                         video_time, view_at, local_date, progress, event_type,
                         raw_json, fetched_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    ON CONFLICT (bvid, view_at) DO UPDATE SET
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
                        ev.bvid, ev.aid, ev.title, ev.up_name, ev.up_mid, ev.cover_url,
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
                "SELECT * FROM watch_events WHERE local_date = ? ORDER BY view_at ASC",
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
                JOIN video_digests v ON v.bvid = w.bvid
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
            bvid=row["bvid"], aid=row["aid"], title=row["title"] or "",
            up_name=row["up_name"] or "", up_mid=row["up_mid"],
            cover_url=row["cover_url"] or "", duration=row["duration"] or 0,
            video_time=row["video_time"] or 0, view_at=row["view_at"] or 0,
            local_date=row["local_date"], progress=row["progress"] or 0,
            event_type=row["event_type"] or "archive", raw=raw,
        )

    # ------------------------------------------------------------- video_meta
    def save_video_meta(self, bvid: str, meta: dict[str, Any]) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO video_meta
                    (bvid, aid, title, up_mid, up_name, cover_url, duration, pubdate,
                     desc, tags_json, category, stat_json, pages_json, fetched_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (bvid) DO UPDATE SET
                    aid=excluded.aid, title=excluded.title, up_mid=excluded.up_mid,
                    up_name=excluded.up_name, cover_url=excluded.cover_url,
                    duration=excluded.duration, pubdate=excluded.pubdate,
                    desc=excluded.desc, tags_json=excluded.tags_json,
                    category=excluded.category, stat_json=excluded.stat_json,
                    pages_json=excluded.pages_json, fetched_at=excluded.fetched_at
                """,
                (
                    bvid, meta.get("aid"), meta.get("title"), meta.get("up_mid"),
                    meta.get("up_name"), meta.get("cover_url"), meta.get("duration") or 0,
                    meta.get("pubdate"), meta.get("desc"),
                    json.dumps(meta.get("tags") or [], ensure_ascii=False),
                    meta.get("category"),
                    json.dumps(meta.get("stat") or {}, ensure_ascii=False),
                    json.dumps(meta.get("pages") or [], ensure_ascii=False),
                    int(time.time()),
                ),
            )

    def get_video_meta(self, bvid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM video_meta WHERE bvid = ?", (bvid,)
            ).fetchone()
        if row is None:
            return None
        return {
            "bvid": row["bvid"], "aid": row["aid"], "title": row["title"],
            "up_mid": row["up_mid"], "up_name": row["up_name"],
            "cover_url": row["cover_url"], "duration": row["duration"] or 0,
            "pubdate": row["pubdate"], "desc": row["desc"] or "",
            "tags": _json_load(row["tags_json"], []),
            "category": row["category"], "stat": _json_load(row["stat_json"], {}),
            "pages": _json_load(row["pages_json"], []),
        }

    # ------------------------------------------------------------- transcript
    def save_transcript(
        self, bvid: str, *, source: str, language: str, text: str,
        segments: Sequence[dict[str, Any]] | None = None,
        coverage: float = 0.0, notes: str = "",
    ) -> None:
        segments = list(segments or [])
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO transcripts
                    (bvid, source, language, chars, coverage, text, segments_json,
                     notes, created_at)
                VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT (bvid) DO UPDATE SET
                    source=excluded.source, language=excluded.language,
                    chars=excluded.chars, coverage=excluded.coverage,
                    text=excluded.text, segments_json=excluded.segments_json,
                    notes=excluded.notes, created_at=excluded.created_at
                """,
                (
                    bvid, source, language, len(text or ""), float(coverage),
                    text or "", json.dumps(segments, ensure_ascii=False), notes,
                    int(time.time()),
                ),
            )

    def get_transcript(self, bvid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM transcripts WHERE bvid = ?", (bvid,)
            ).fetchone()
        if row is None:
            return None
        return {
            "bvid": row["bvid"], "source": row["source"], "language": row["language"],
            "chars": row["chars"], "coverage": row["coverage"],
            "text": row["text"] or "", "segments": _json_load(row["segments_json"], []),
            "notes": row["notes"] or "",
        }

    # ------------------------------------------------------------ frame_notes
    def save_frame_notes(
        self, bvid: str, *, model: str, frames: Sequence[dict[str, Any]], summary: str
    ) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO frame_notes (bvid, model, frames_json, summary, created_at)
                VALUES (?,?,?,?,?)
                ON CONFLICT (bvid) DO UPDATE SET
                    model=excluded.model, frames_json=excluded.frames_json,
                    summary=excluded.summary, created_at=excluded.created_at
                """,
                (bvid, model, json.dumps(list(frames), ensure_ascii=False),
                 summary, int(time.time())),
            )

    def get_frame_notes(self, bvid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM frame_notes WHERE bvid = ?", (bvid,)
            ).fetchone()
        if row is None:
            return None
        return {
            "bvid": row["bvid"], "model": row["model"],
            "frames": _json_load(row["frames_json"], []),
            "summary": row["summary"] or "",
        }

    # ------------------------------------------------------------ video_digests
    def save_video_digest(self, bvid: str, payload: dict[str, Any]) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO video_digests
                  (bvid, status, one_liner, summary, key_points_json, tags_json,
                   category, quality_score, sentiment, action_items_json, ads_json,
                   visual_json, chapters_json, watch_minutes, token_usage_json,
                   error, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (bvid) DO UPDATE SET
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
                    bvid, payload.get("status") or "pending",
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

    def get_video_digest(self, bvid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM video_digests WHERE bvid = ?", (bvid,)
            ).fetchone()
        if row is None:
            return None
        return {
            "bvid": row["bvid"], "status": row["status"],
            "one_liner": row["one_liner"] or "", "summary": row["summary"] or "",
            "key_points": _json_load(row["key_points_json"], []),
            "tags": _json_load(row["tags_json"], []),
            "category": row["category"] or "",
            "quality_score": row["quality_score"],
            "sentiment": row["sentiment"] or "",
            "action_items": _json_load(row["action_items_json"], []),
            "ads": _json_load(row["ads_json"], []),
            "visual": _json_load(row["visual_json"], {}),
            "chapters": _json_load(_row_get(row, "chapters_json"), []),
            "watch_minutes": row["watch_minutes"] or 0.0,
            "token_usage": _json_load(row["token_usage_json"], {}),
            "error": row["error"] or "",
        }

    def digests_for_bvids(self, bvids: Sequence[str]) -> dict[str, dict[str, Any]]:
        if not bvids:
            return {}
        unique = list(dict.fromkeys(bvids))
        result: dict[str, dict[str, Any]] = {}
        with self._lock:
            for chunk in _chunked(unique):
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT * FROM video_digests WHERE bvid IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    result[row["bvid"]] = {
                        "bvid": row["bvid"], "status": row["status"],
                        "one_liner": row["one_liner"] or "", "summary": row["summary"] or "",
                        "key_points": _json_load(row["key_points_json"], []),
                        "tags": _json_load(row["tags_json"], []),
                        "category": row["category"] or "",
                        "quality_score": row["quality_score"],
                        "sentiment": row["sentiment"] or "",
                        "action_items": _json_load(row["action_items_json"], []),
                        "ads": _json_load(row["ads_json"], []),
                        "visual": _json_load(row["visual_json"], {}),
                        "chapters": _json_load(_row_get(row, "chapters_json"), []),
                        "watch_minutes": row["watch_minutes"] or 0.0,
                        "token_usage": _json_load(row["token_usage_json"], {}),
                        "error": row["error"] or "",
                    }
        return result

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
                        SELECT w.local_date AS d, w.bvid AS bvid,
                               w.video_time AS video_time, v.tags_json AS tags_json
                        FROM watch_events w
                        LEFT JOIN video_digests v ON v.bvid = w.bvid
                        WHERE w.local_date IN ({placeholders})
                        """,
                        tuple(chunk),
                    ).fetchall()
                )
        per_date: dict[str, dict[str, Any]] = {}
        seen_bvids: dict[str, set[str]] = {}
        seen_tags: dict[str, set[str]] = {}
        for row in rows:
            d = row["d"]
            bucket = per_date.setdefault(
                d, {"date": d, "seconds": 0, "videos": 0, "tags": []}
            )
            bucket["seconds"] += row["video_time"] or 0
            bvid = row["bvid"]
            if bvid not in seen_bvids.setdefault(d, set()):
                seen_bvids[d].add(bvid)
                bucket["videos"] += 1
            for tag in _json_load(row["tags_json"], []) or []:
                if tag not in seen_tags.setdefault(d, set()):
                    seen_tags[d].add(tag)
                    bucket["tags"].append(tag)
        return [per_date[d] for d in dates if d in per_date]

    # ------------------------------------------------------------- video_tags
    def save_video_tags(self, bvid: str, payload: dict[str, Any]) -> None:
        with self._cursor() as cur:
            cur.execute(
                """
                INSERT INTO video_tags
                    (bvid, domain, domain_confidence, format, format_confidence,
                     intent, depth, topics_json, source, rule_hint_json, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT (bvid) DO UPDATE SET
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
                    bvid, payload.get("domain"),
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

    def get_video_tags(self, bvid: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM video_tags WHERE bvid = ?", (bvid,)
            ).fetchone()
        return self._row_to_tags(row) if row else None

    def tags_for_bvids(self, bvids: Sequence[str]) -> dict[str, dict[str, Any]]:
        if not bvids:
            return {}
        unique = list(dict.fromkeys(bvids))
        result: dict[str, dict[str, Any]] = {}
        with self._lock:
            for chunk in _chunked(unique):
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT * FROM video_tags WHERE bvid IN ({placeholders})",
                    tuple(chunk),
                ).fetchall()
                for row in rows:
                    result[row["bvid"]] = self._row_to_tags(row)
        return result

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
                        SELECT w.local_date AS d, w.bvid, w.view_at, w.duration, w.video_time,
                               w.progress, w.title, w.up_name, t.domain, t.format, t.intent, t.depth,
                               t.topics_json, t.domain_confidence
                        FROM watch_events w
                        LEFT JOIN video_tags t ON t.bvid = w.bvid
                        WHERE w.local_date IN ({placeholders})
                        """,
                        tuple(chunk),
                    ).fetchall()
                )
        out = []
        for row in rows:
            out.append({
                "date": row["d"], "bvid": row["bvid"], "title": row["title"],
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
            "bvid": row["bvid"],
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


def _row_get(row, key, default=None):
    """sqlite3.Row 不支持 get()；缺列时返回默认值。"""
    try:
        return row[key]
    except (IndexError, KeyError):
        return default


def _json_load(raw: str | None, default: Any) -> Any:
    if not raw:
        return default
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return default
