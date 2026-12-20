"""Canonical new-install DDL. Keep media identity separate from optional metadata."""

SCHEMA_VERSION = 3
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    app_version TEXT NOT NULL,
    applied_at INTEGER NOT NULL,
    duration_ms INTEGER NOT NULL,
    checksum TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_items (
    id INTEGER PRIMARY KEY,
    platform TEXT NOT NULL,
    external_id TEXT NOT NULL,
    part_id TEXT NOT NULL DEFAULT '',
    UNIQUE(platform, external_id, part_id)
);

CREATE TABLE IF NOT EXISTS watch_events (
    event_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    media_id INTEGER NOT NULL REFERENCES media_items(id),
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
    UNIQUE (media_id, view_at)
);
CREATE INDEX IF NOT EXISTS idx_watch_date ON watch_events (local_date);
CREATE INDEX IF NOT EXISTS idx_watch_media ON watch_events (media_id);
CREATE INDEX IF NOT EXISTS idx_watch_date_view ON watch_events (local_date, view_at DESC);

CREATE TABLE IF NOT EXISTS video_meta (
    media_id INTEGER NOT NULL UNIQUE REFERENCES media_items(id),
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
    media_id INTEGER NOT NULL UNIQUE REFERENCES media_items(id),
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
    media_id INTEGER NOT NULL UNIQUE REFERENCES media_items(id),
    model       TEXT,
    frames_json TEXT,            -- [{ts, keyframe_url, note}]
    summary     TEXT,
    created_at  INTEGER
);

CREATE TABLE IF NOT EXISTS video_digests (
    media_id INTEGER NOT NULL UNIQUE REFERENCES media_items(id),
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
    updated_at    INTEGER,
    chapters_json TEXT
);

CREATE TABLE IF NOT EXISTS video_tags (
    media_id INTEGER NOT NULL UNIQUE REFERENCES media_items(id),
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
