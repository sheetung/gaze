"""离线测试：不联网、不调用真实模型。

覆盖点：
* WBI 签名与字幕优先级（接口层算法，容易随上游变化而错）
* 历史记录条目规整（跨天、非视频类型、字段缺失）
* 时长估算与重复合并（直接影响日报数字是否可信）
* 统计聚合（分区/UP/时段/完播率）
* 分块、时间戳规划、JSON 宽容解析
* SQLite 幂等与断点续跑
* 渲染产物（Markdown 层级、HTML 自包含、无外链依赖）
* 端到端：脚本化客户端 + 假 LLM 跑完整流程
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from gaze.config import DEFAULT_CONFIG, load_config
from gaze.digest.analyzer import build_items_payload, compute_stats
from gaze.digest.profile import (
    all_vocab,
    build_profile,
    previous_window,
    render_narrative,
    window_dates,
)
from gaze.taxonomy import classify_by_rules, normalize_llm_result
from gaze.fetch.bilibili import (
    SubtitleResult,
    _coverage_ratio,
    _normalize_segments,
    date_window,
    history_item_to_event,
    mixin_key,
    relevance_score,
    subtitle_priority,
    text_similarity,
    title_needles,
    wbi_sign,
)
from gaze.llm.client import LLMError, Usage, extract_json
from gaze.render.report import build_bundle, render_html, render_markdown, save_report
from gaze.store import Store, WatchEvent
from gaze.summarize.video import split_chunks
from gaze.transcript.pipeline import Transcript
from gaze.vision.sampler import align_transcript, plan_timestamps

TZ = ZoneInfo("Asia/Shanghai")


# ----------------------------------------------------------------- 接口层算法
def test_mixin_key_uses_fixed_table():
    img = "7cd084941338484aae1ad9425b84077c"
    sub = "4932caff0ff746eab6f01bf08b70ac45"
    key = mixin_key("", img, sub)
    assert len(key) == 32
    # 同样的输入必须得到同样结果（算法是确定性的）
    assert key == mixin_key("", img, sub)


def test_wbi_sign_is_deterministic_and_strips_special_chars():
    params = {"cid": 123, "aid": 456, "keyword": "a(b)!c"}
    a = wbi_sign(params, "m" * 32, ts=1700000000)
    b = wbi_sign(params, "m" * 32, ts=1700000000)
    assert a == b
    assert a["wts"] == 1700000000
    assert len(a["w_rid"]) == 32
    # 不同密钥必须得到不同签名
    c = wbi_sign(params, "n" * 32, ts=1700000000)
    assert a["w_rid"] != c["w_rid"]


def test_wbi_sign_skips_none_values():
    signed = wbi_sign({"a": 1, "b": None}, "m" * 32, ts=1)
    assert "b" not in signed


def test_subtitle_priority_order():
    tracks = [{"lan": "en"}, {"lan": "ai-en"}, {"lan": "zh-CN"}, {"lan": "zh"}, {"lan": "ai-zh"}]
    ordered = [t["lan"] for t in sorted(tracks, key=subtitle_priority)]
    assert ordered == ["ai-zh", "zh", "zh-CN", "ai-en", "en"]


def test_normalize_segments_sorts_and_drops_bad_entries():
    body = [
        {"from": 5, "to": 6, "content": "  第二句  "},
        {"from": 1, "to": 2, "content": "第一句"},
        {"from": 3, "to": 4, "content": ""},
        {"from": "bad", "to": 1, "content": "坏数据"},
        {"from": 7, "to": 8, "content": "超长"},
    ]
    segs = _normalize_segments(body)
    assert [s["text"] for s in segs] == ["第一句", "第二句", "超长"]
    assert segs[0]["start"] == 1.0


def test_coverage_ratio_never_exceeds_one():
    segs = [
        {"start": 0, "end": 10, "text": "a"},
        {"start": 5, "end": 20, "text": "b"},   # 与上一句重叠
    ]
    ratio = _coverage_ratio(segs)
    assert 0.9 <= ratio <= 1.0
    assert _coverage_ratio([]) == 0.0


# ------------------------------------------------- 字幕与标题相关性（防错轨）
def test_relevance_score_detects_off_topic_subtitle():
    """真实踩过的坑：标题讲日本井盖，拿到的字幕是手机评测。"""
    title = "城市观察：某国的井盖设计"
    tags = ["日本", "日本人", "记录"]
    wrong = "那相信这几天大家看完评测 可以跟我得出相同的结论 今年这个牙膏口味 苹果 pro max 充电宝"
    score = relevance_score(title, tags, wrong)
    assert score is not None
    assert score < 0.12          # 应被判为错轨


def test_relevance_score_accepts_matching_subtitle():
    title = "城市观察：某国的井盖设计"
    tags = ["日本", "记录"]
    good = "在这座城市 井盖是很有特色的 每个地方都有自己设计的井盖 设计也很离谱 记录一下"
    score = relevance_score(title, tags, good)
    assert score is not None
    assert score >= 0.12


def test_relevance_score_returns_none_for_unjudgeable_title():
    # 纯 emoji 标题没有实词，不应据此丢弃字幕
    assert relevance_score("🍬噔噔噔噔噔噔🍬", [], "任意内容") is None


def test_text_similarity_distinguishes_content():
    assert text_similarity("苹果手机评测内容", "苹果手机评测内容") > 0.9
    assert text_similarity("苹果手机评测", "日本井盖防盗记录") < 0.3


def test_title_needles_extracts_chinese_fragments():
    needles = title_needles("华为WATCH Air超细体验")
    assert any("华为" in n for n in needles)
    assert "watch" in needles
    # 太短的词与纯数字应被排除
    assert all(len(n) >= 2 for n in needles)
    assert "123" not in title_needles("123 测试")


# ----------------------------------------------------------------- 历史条目
def _raw_history(bvid="BV1demoTEST1", view_at=1700000000, business="archive"):
    return {
        "title": "标题",
        "cover": "https://i0.hdslb.com/x.jpg",
        "author_name": "UP主",
        "author_mid": 123,
        "view_at": view_at,
        "progress": 300,
        "business": business,
        "history": {
            "oid": 999,
            "bvid": bvid,
            "page": 1,
            "cid": 888,
            "part": "P1",
            "business": business,
            "dt": 2,
        },
    }


def test_history_item_maps_local_date_by_timezone():
    # UTC 2023-11-14 16:53 → 北京时间次日 00:53
    raw = _raw_history(view_at=1700000000)
    ev = history_item_to_event(raw, TZ)
    assert ev is not None
    assert ev["local_date"] == "2023-11-15"
    assert ev["bvid"] == "BV1demoTEST1"
    assert ev["up_name"] == "UP主"


def test_history_item_without_bvid_is_dropped():
    raw = _raw_history(bvid="", business="live")
    assert history_item_to_event(raw, TZ) is None


def test_history_item_without_view_at_is_dropped():
    raw = _raw_history()
    raw["view_at"] = 0
    assert history_item_to_event(raw, TZ) is None


def test_date_window_is_exactly_one_local_day():
    start, end = date_window("2026-12-06", TZ)
    assert end - start == 86400
    assert datetime.fromtimestamp(start, TZ).strftime("%Y-%m-%d %H:%M") == "2026-12-06 00:00"
    assert datetime.fromtimestamp(end - 1, TZ).strftime("%Y-%m-%d %H:%M") == "2026-12-06 23:59"


# ----------------------------------------------------------------- 时长与合并
def test_watched_seconds_prefers_video_time():
    ev = WatchEvent("BV1", 1, "t", "u", 1, "", duration=600, video_time=480,
                    view_at=1, local_date="2026-01-01", progress=520)
    assert ev.watched_seconds == 480


def test_watched_seconds_never_exceeds_duration():
    ev = WatchEvent("BV1", 1, "t", "u", 1, "", duration=100, video_time=500,
                    view_at=1, local_date="2026-01-01")
    assert ev.watched_seconds == 100


def test_watched_seconds_is_zero_when_unknown():
    """拿不到可靠进度时就记 0，不能按总时长估一半把“划走”算成“看了一半”。"""
    ev = WatchEvent("BV1", 1, "t", "u", 1, "", duration=200, video_time=0,
                    view_at=1, local_date="2026-01-01", progress=-1)
    assert ev.watched_seconds == 0


def test_history_finished_means_fully_watched():
    """progress = -1 在 B 站表示“已看完”，应记为完整时长。"""
    raw = _raw_history(view_at=1700000000)
    raw["progress"] = -1
    raw["duration"] = 600
    raw["is_finish"] = 1
    ev = history_item_to_event(raw, TZ)
    assert ev is not None
    assert ev["duration"] == 600
    assert ev["video_time"] == 600
    assert WatchEvent(**ev).watched_seconds == 600


def test_history_partial_progress_is_respected():
    raw = _raw_history(view_at=1700000000)
    raw["progress"] = 120
    raw["duration"] = 600
    raw["is_finish"] = 0
    ev = history_item_to_event(raw, TZ)
    assert ev is not None
    assert ev["video_time"] == 120
    assert WatchEvent(**ev).watched_seconds == 120


def test_merge_repeats_keeps_order_and_max_progress():
    from gaze.service import _merge_repeats

    a = WatchEvent("BVA", 1, "A", "u", 1, "", duration=100, video_time=30,
                   view_at=10, local_date="d")
    b = WatchEvent("BVB", 2, "B", "u", 1, "", duration=100, video_time=50,
                   view_at=20, local_date="d")
    a2 = WatchEvent("BVA", 1, "A", "u", 1, "", duration=100, video_time=90,
                    view_at=30, local_date="d")
    merged = _merge_repeats([a, b, a2])
    assert [e.bvid for e in merged] == ["BVA", "BVB"]
    assert merged[0].video_time == 90


# ----------------------------------------------------------------- 统计
def _event(bvid, hour, duration=600, watched=600, up="UP-A", view_at=None):
    ts = view_at if view_at is not None else int(
        datetime(2026, 12, 6, hour, 0, tzinfo=TZ).timestamp()
    )
    return WatchEvent(bvid, 1, f"标题{bvid}", up, 1, "", duration=duration,
                      video_time=watched, view_at=ts, local_date="2026-12-06")


def test_compute_stats_aggregates():
    events = [_event("A", 9), _event("B", 10, watched=300), _event("C", 21, watched=200)]
    digests = {
        "A": {"category": "技术", "tags": ["RAG"], "visual": {"evidence_quality": "strong"}},
        "B": {"category": "技术", "tags": ["RAG", "前端"], "visual": {"evidence_quality": "weak"}},
    }
    stats = compute_stats(events, digests, TZ, "2026-12-06")
    assert stats.video_count == 3
    assert stats.distinct_count == 3
    assert stats.total_seconds == 600 + 300 + 200
    assert stats.categories["技术"] == 2
    assert stats.categories["未分类"] == 1
    assert stats.tags["RAG"] == 2
    assert stats.first_view == "09:00"
    assert stats.last_view == "21:00"
    assert stats.evidence_mix == {"strong": 1, "weak": 1}
    # 300 秒=5 分钟单独段，600 秒=10 分钟单独段
    assert stats.median_watch_seconds == 300


def test_longest_session_sums_watched_minutes_within_one_sitting():
    ev_a = _event("A", 9)
    ev_b = _event("B", 9, view_at=ev_a.view_at + 600)   # 相隔 10 分钟 → 同一段
    ev_c = _event("C", 14)                              # 相隔 4 小时 → 新的一段
    stats = compute_stats([ev_a, ev_b, ev_c], {}, TZ, "2026-12-06")
    assert stats.longest_session_minutes == 20          # 两条各 10 分钟累加


def test_longest_session_handles_single_video():
    stats = compute_stats([_event("A", 9)], {}, TZ, "2026-12-06")
    assert stats.longest_session_minutes == 10


def test_completion_rate_counts_fully_watched():
    events = [
        _event("A", 9, duration=100, watched=95),
        _event("B", 10, duration=100, watched=20),
    ]
    stats = compute_stats(events, {}, TZ, "2026-12-06")
    assert stats.completion_rate == 0.5


def test_empty_day_stats_are_zero():
    stats = compute_stats([], {}, TZ, "2026-12-06")
    assert stats.video_count == 0
    assert stats.as_dict()["total_minutes"] == 0


def test_build_items_payload_truncates_key_points():
    events = [_event("A", 9)]
    digests = {"A": {"one_liner": "x", "key_points": [str(i) for i in range(10)],
                     "tags": ["t"], "category": "技术", "visual": {"evidence_quality": "strong"}}}
    items = build_items_payload(events, digests, {})
    assert len(items[0]["key_points"]) == 4


# ----------------------------------------------------------------- 分块与规划
def test_split_chunks_respects_size_and_keeps_all_text():
    text = "".join(f"第{i}句话。" for i in range(500))
    chunks = split_chunks(text, 300, 30)
    assert len(chunks) > 1
    assert all(len(c) <= 300 + 50 for c in chunks)
    # 拼接后应基本覆盖原文（允许重叠带来的重复）
    assert len("".join(chunks)) >= len(text)


def test_split_chunks_short_text_returns_single_chunk():
    assert split_chunks("很短的一段话。", 1000, 50) == ["很短的一段话。"]
    assert split_chunks("", 1000, 50) == []


def test_plan_timestamps_respects_limits():
    from gaze.config import VisionSettings

    cfg = VisionSettings(enabled=True, max_frames=8, min_interval_sec=20, scene_detect=True,
                         frame_long_edge=720, frames_per_request=4,
                         run_when_transcript_chars_below=1500,
                         run_when_subtitle_coverage_below=0.45)
    points = plan_timestamps(3600, cfg)
    assert 1 <= len(points) <= 8
    assert points == sorted(points)
    assert points[0] >= 3600 * 0.02


def test_plan_timestamps_samples_partially_watched_region():
    from gaze.config import VisionSettings

    cfg = VisionSettings(enabled=True, max_frames=6, min_interval_sec=60, scene_detect=True,
                         frame_long_edge=720, frames_per_request=4,
                         run_when_transcript_chars_below=1500,
                         run_when_subtitle_coverage_below=0.45)
    points = plan_timestamps(3600, cfg, watched_seconds=300)
    assert any(p <= 300 for p in points)


def test_plan_timestamps_prefers_scene_changes():
    """场景切换点优先占用预算，不足部分用均匀点补齐。"""
    from gaze.config import VisionSettings

    settings = VisionSettings(
        enabled=True, max_frames=6, min_interval_sec=20, scene_detect=True,
        frame_long_edge=720, frames_per_request=4,
        run_when_transcript_chars_below=1500,
        run_when_subtitle_coverage_below=0.45,
    )

    # 600 秒视频，场景点集中在 100/200/300 秒附近
    points = plan_timestamps(600, settings, scene_times=[100.0, 200.0, 300.0])
    assert len(points) == 6
    # 场景点被选中（允许 0.01 的取整误差）
    for scene in (100.0, 200.0, 300.0):
        assert any(abs(p - scene) < 0.01 for p in points), f"{scene} 未被选中"
    # 仍然覆盖到下半段（说明用均匀点补齐了）
    assert any(p > 450 for p in points)

    # 场景点过密时按 min_interval 去重
    dense = plan_timestamps(600, settings, scene_times=[100.0, 105.0, 110.0, 115.0])
    picked = [p for p in dense if 99 <= p <= 116]
    assert len(picked) == 1, picked

    # 没有场景点时退化为纯均匀
    plain = plan_timestamps(600, settings)
    assert len(plain) == 6


def test_align_transcript_picks_nearest_segment():
    t = Transcript("BV1", "ai", "文本", segments=[
        {"start": 0, "end": 5, "text": "开场白"},
        {"start": 60, "end": 65, "text": "正题在这里"},
    ])
    assert "正题" in align_transcript(t, 60)
    # 远离所有片段时退回最近的一段，而不是返回空
    assert align_transcript(t, 3000) != ""


# ----------------------------------------------------------------- JSON 解析
def test_extract_json_handles_fence_and_prefix():
    assert extract_json('```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('好的，结果是：{"a": {"b": [1,2]}} 希望有帮助') == {"a": {"b": [1, 2]}}
    assert extract_json('[1, 2, 3]') == [1, 2, 3]


def test_extract_json_handles_braces_inside_strings():
    payload = '{"text": "这里有 } 不是结束", "n": 1}'
    assert extract_json(payload) == {"text": "这里有 } 不是结束", "n": 1}


def test_extract_json_raises_on_garbage():
    with pytest.raises(LLMError):
        extract_json("完全不是 JSON")


def test_usage_accumulates():
    u = Usage()
    u.add(Usage(prompt_tokens=10, completion_tokens=5))
    u.add(Usage(prompt_tokens=1, completion_tokens=1))
    assert u.as_dict() == {"prompt_tokens": 11, "completion_tokens": 6, "total_tokens": 17}


# ----------------------------------------------------------------- 存储层
@pytest.fixture()
def store(tmp_path: Path) -> Store:
    s = Store(tmp_path / "t.sqlite3")
    yield s
    s.close()


def test_store_upsert_is_idempotent(store: Store):
    ev = _event("A", 9)
    store.upsert_events([ev])
    store.upsert_events([ev])
    assert len(store.events_for_date("2026-12-06")) == 1


def test_store_keeps_max_video_time_on_conflict(store: Store):
    first = _event("A", 9, watched=100)
    store.upsert_events([first])
    second = _event("A", 9, watched=500)  # 同一 bvid + view_at
    store.upsert_events([second])
    events = store.events_for_date("2026-12-06")
    assert events[0].video_time == 500


def test_store_digest_roundtrip(store: Store):
    store.save_video_digest("A", {
        "status": "done", "one_liner": "一句话", "summary": "正文",
        "key_points": ["p1"], "tags": ["t1"], "category": "技术",
        "ads": [{"ts": "1:00", "why": "推广"}],
        "visual": {"evidence_quality": "medium"},
    })
    got = store.get_video_digest("A")
    assert got["one_liner"] == "一句话"
    assert got["key_points"] == ["p1"]
    assert got["ads"][0]["why"] == "推广"
    assert got["visual"]["evidence_quality"] == "medium"


def test_store_transcript_roundtrip(store: Store):
    store.save_transcript("A", source="ai", language="ai-zh", text="你好",
                          segments=[{"start": 0, "end": 1, "text": "你好"}], coverage=0.9)
    got = store.get_transcript("A")
    assert got["source"] == "ai"
    assert got["segments"][0]["text"] == "你好"


def test_store_dates_with_events(store: Store):
    store.upsert_events([_event("A", 9)])
    assert store.dates_with_events() == ["2026-12-06"]


# ----------------------------------------------------------------- 渲染
def _bundle(tmp_path: Path):
    events = [_event("A", 9), _event("B", 21, watched=120)]
    digests = {
        "A": {"status": "done", "one_liner": "一句话A", "summary": "# 小结\n内容A",
              "key_points": ["要点A"], "tags": ["RAG"], "category": "技术",
              "quality_score": 8.0, "action_items": ["去做A"],
              "ads": [{"ts": "3:00", "why": "出现优惠码"}],
              "visual": {"evidence_quality": "strong"}},
        "B": {"status": "failed", "error": "字幕获取失败",
              "visual": {"evidence_quality": "weak"}},
    }
    metas = {e.bvid: {"title": f"标题{e.bvid}", "up_name": "UP"} for e in events}
    stats = compute_stats(events, digests, TZ, "2026-12-06").as_dict()
    return build_bundle(
        date="2026-12-06", stats=stats, events=events, digests=digests, metas=metas,
        analysis={"overview_md": "# 今日概览\n总览正文", "themes": [
            {"name": "主题A", "items": ["标题A"], "insight": "洞察"}]},
        tz=TZ, cover_dir=None, inline_thumbnails=False,
    )


def test_markdown_has_expected_sections(tmp_path: Path):
    md = render_markdown(_bundle(tmp_path))
    assert md.startswith("# B站观看日报 · 2026-12-06")
    assert "## 整体分析" in md
    assert "### 今日概览" in md          # 标题被降级，不与日报标题打架
    assert "### 1. 标题A" in md
    assert "⚠️ 含推广段落" in md
    assert "总结未完成" in md
    assert "数据附录" in md


def test_html_is_self_contained(tmp_path: Path):
    html = render_html(_bundle(tmp_path))
    assert "<!DOCTYPE html>" in html
    # 不允许依赖外部 CDN 资源
    assert not re.search(r'<(script|link)[^>]+(src|href)="https?://', html)
    # 数据以内联 JSON 注入，且不会提前闭合 script
    assert "application/json" in html
    assert "</script>" in html


def test_save_report_writes_both_formats(tmp_path: Path):
    written = save_report(_bundle(tmp_path), tmp_path, formats=["markdown", "html"],
                          filename="{date}-bilibili-daily")
    assert written["markdown"].exists()
    assert written["html"].exists()
    assert written["markdown"].name == "2026-12-06-bilibili-daily.md"


# ----------------------------------------------------------------- 标签与画像
def test_rule_classifier_identifies_exam_course():
    r = classify_by_rules(title="26下四级听力-第一讲 基本做题方法",
                          tags=["四级", "英语"], duration=1860)
    assert r.domain == "education"
    assert r.format == "course"
    assert r.intent == "learn"
    assert r.depth == "deep"


def test_rule_classifier_identifies_gadget_review():
    r = classify_by_rules(title="华为WATCH Air超细体验！和GT7Pro对比要怎么选？",
                          tags=["智能手表"], duration=960)
    assert r.domain == "tech"
    assert r.format == "review"
    assert r.intent == "decide"


def test_rule_classifier_falls_back_to_other_without_keywords():
    r = classify_by_rules(title="zzz qqq", tags=[], duration=120)
    assert r.domain == "other"


def test_topics_drop_stopwords_and_duplicates():
    r = classify_by_rules(title="随便", tags=["日常", "RAG", "RAG", "自制"])
    assert "日常" not in r.topics
    assert r.topics.count("RAG") == 1


def test_normalize_llm_result_rejects_unknown_ids():
    fallback = classify_by_rules(title="华为手机测评", tags=["手机"], duration=600)
    out = normalize_llm_result(
        {"domain": "not-a-domain", "format": "tutorial",
         "intent": "learn", "depth": "skim", "topics": ["华为"], "confidence": 0.8},
        fallback,
    )
    assert out.domain == fallback.domain       # 非法值退回规则结果
    assert out.format == "tutorial"
    assert out.source == "llm"
    assert out.topics == ["华为"]


def test_profile_weights_by_watch_minutes_not_count():
    """1 条 60 分钟的教程不该被 10 条 10 秒的短视频淹没。"""
    rows = [
        {"bvid": "A", "domain": "education", "format": "course", "intent": "learn",
         "depth": "deep", "topics": ["四级"], "duration": 3600, "video_time": 3600,
         "progress": -1, "view_at": 1700000000, "title": "t", "up_name": "u"},
    ]
    for i in range(10):
        rows.append({"bvid": f"B{i}", "domain": "entertainment", "format": "entertainment",
                     "intent": "relax", "depth": "skim", "topics": ["段子"],
                     "duration": 30, "video_time": 10, "progress": 10,
                     "view_at": 1700000100 + i, "title": "t", "up_name": "u"})
    profile = build_profile(rows, tz=TZ, days=30, date_from="2026-11-07", date_to="2026-12-06")
    assert profile.weight_mode == "minutes"
    top = profile.by_domain[0]
    assert top.key == "education"
    assert profile.learning_share > 0.9


def test_profile_untagged_counts_other_domain():
    rows = [{"bvid": f"X{i}", "domain": "other", "format": "other", "intent": "info",
             "depth": "medium", "topics": [], "duration": 100, "video_time": 50,
             "progress": 50, "view_at": 1700000000, "title": "t", "up_name": ""}
            for i in range(3)]
    profile = build_profile(rows, tz=TZ, days=7, date_from="2026-11-30", date_to="2026-12-06")
    assert profile.untagged == 3


def test_profile_trends_compare_shares():
    cur = [{"bvid": "A", "domain": "education", "format": "course", "intent": "learn",
            "depth": "deep", "topics": [], "duration": 600, "video_time": 600,
            "progress": -1, "view_at": 1700000000, "title": "t", "up_name": ""}]
    prev = [{"bvid": "B", "domain": "entertainment", "format": "entertainment",
             "intent": "relax", "depth": "skim", "topics": [], "duration": 600,
             "video_time": 600, "progress": -1, "view_at": 1699000000,
             "title": "t", "up_name": ""}]
    profile = build_profile(cur, tz=TZ, days=7, date_from="2026-11-30",
                            date_to="2026-12-06", prev_rows=prev)
    assert profile.trends
    labels = {t["domain"]: t for t in profile.trends}
    assert labels["education"]["direction"] == "up"
    assert labels["entertainment"]["direction"] == "down"


def test_profile_narrative_is_readable():
    rows = [{"bvid": "A", "domain": "tech", "format": "review", "intent": "decide",
             "depth": "medium", "topics": ["智能手表"], "duration": 900,
             "video_time": 800, "progress": -1, "view_at": 1700000000,
             "title": "t", "up_name": "UP"}]
    profile = build_profile(rows, tz=TZ, days=7, date_from="2026-11-30", date_to="2026-12-06")
    text = render_narrative(profile)
    assert "科技数码" in text
    assert len(text) > 20


def test_profile_reports_actual_days_not_just_window():
    """窗口设 30 天但只有 1 天数据时，必须据实说明，不能声称“过去 30 天”。"""
    rows = [{"bvid": "A", "domain": "tech", "format": "review", "intent": "decide",
             "depth": "medium", "topics": ["智能手表"], "duration": 900,
             "video_time": 800, "progress": -1, "view_at": 1700000000,
             "title": "t", "up_name": "UP", "date": "2026-12-06"}]
    profile = build_profile(rows, tz=TZ, days=30, date_from="2026-11-07", date_to="2026-12-06")
    assert profile.days == 30
    assert profile.days_with_data == 1
    assert profile.first_date == "2026-12-06"
    payload = profile.as_dict()
    assert payload["days_with_data"] == 1
    text = render_narrative(profile)
    assert "只有" in text and "1 天" in text
    assert "过去 30 天" not in text


def test_profile_counts_multiple_days():
    rows = []
    for i, d in enumerate(["2026-12-04", "2026-12-05", "2026-12-06"]):
        rows.append({"bvid": f"A{i}", "domain": "tech", "format": "review",
                     "intent": "decide", "depth": "medium", "topics": [],
                     "duration": 600, "video_time": 500, "progress": -1,
                     "view_at": 1700000000 + i, "title": "t", "up_name": "", "date": d})
    profile = build_profile(rows, tz=TZ, days=30, date_from="2026-11-07", date_to="2026-12-06")
    assert profile.days_with_data == 3
    assert profile.first_date == "2026-12-04"
    assert profile.last_date == "2026-12-06"


def test_window_helpers():
    dates = window_dates("2026-12-06", 3)
    assert dates == ["2026-12-04", "2026-12-05", "2026-12-06"]
    prev_from, prev_to = previous_window("2026-12-04", 3, TZ)
    assert prev_to == "2026-12-03"
    assert prev_from == "2026-12-01"


def test_store_tags_roundtrip(store: Store):
    store.save_video_tags("A", {
        "domain": "education", "domain_confidence": 0.9,
        "format": "course", "format_confidence": 0.8,
        "intent": "learn", "depth": "deep",
        "topics": ["四级", "听力"], "source": "manual",
        "rule_hint": {"domain": "education"},
    })
    got = store.get_video_tags("A")
    assert got["domain"] == "education"
    assert got["topics"] == ["四级", "听力"]
    assert got["source"] == "manual"
    assert store.tags_for_bvids(["A"])["A"]["intent"] == "learn"






def test_vocab_seeds_and_reuses(tmp_path: Path):
    """同一个词第二次出现必须复用同一个 key，不能越积越多。"""
    from gaze import vocab

    store = Store(tmp_path / "v.sqlite3")
    try:
        vocab.ensure_seeds(store)
        before = len(store.vocab_rows("domain"))
        k1 = vocab.resolve(store, "domain", "科技数码")
        k2 = vocab.resolve(store, "domain", "科技数码")
        assert k1 == k2 == "tech"
        assert len(store.vocab_rows("domain")) == before   # 没有新增
        assert store.vocab_rows("domain")[0]["usage"] >= 0
    finally:
        store.close()


def test_vocab_creates_new_term_and_keeps_it(tmp_path: Path):
    """词表里没有的词应自动登记，之后可被复用（这就是“词表会长大”）。"""
    from gaze import vocab

    store = Store(tmp_path / "v2.sqlite3")
    try:
        vocab.ensure_seeds(store)
        key = vocab.resolve(store, "domain", "玄学")
        assert key and key not in {"tech", "life", "other"}
        labels = {r["label"] for r in store.vocab_rows("domain")}
        assert "玄学" in labels
        # 第二次应当命中同一条
        assert vocab.resolve(store, "domain", "玄学") == key
    finally:
        store.close()


def test_vocab_syncs_into_memory_labels(tmp_path: Path):
    from gaze import vocab
    from gaze.taxonomy import DOMAIN_LABEL

    store = Store(tmp_path / "v3.sqlite3")
    try:
        vocab.ensure_seeds(store)
        key = vocab.resolve(store, "domain", "玄学")
        vocab.sync_labels(store)
        assert DOMAIN_LABEL.get(key) == "玄学"
        assert DOMAIN_LABEL.get("tech") == "科技数码"   # 种子仍在
    finally:
        store.close()


@pytest.mark.asyncio
async def test_tag_video_reuses_vocabulary(tmp_path: Path):
    """模型返回已有词时复用；返回新词时登记——两种情况都要能存进 video_tags。"""
    from gaze import vocab
    from gaze.tagging import tag_video

    class LabelLLM:
        def __init__(self, payload):
            self.payload = payload
            self.settings = type("S", (), {"api_key": "k", "item_model": "m"})()

        @property
        def has_vision(self):
            return False

        async def chat_json(self, *a, **kw):
            return self.payload, None

    store = Store(tmp_path / "v4.sqlite3")
    try:
        vocab.ensure_seeds(store)
        llm = LabelLLM({"domain": "科技数码", "format": "测评对比", "intent": "做决策",
                        "depth": "中", "topics": ["智能手表"], "confidence": 0.9})
        r1 = await tag_video(llm, title="x", store=store)
        assert r1.domain == "tech" and r1.format == "review" and r1.intent == "decide"

        before = len(store.vocab_rows("domain"))
        r2 = await tag_video(llm, title="x", store=store)
        assert r2.domain == "tech"
        assert len(store.vocab_rows("domain")) == before   # 复用，不新增

        llm2 = LabelLLM({"domain": "玄学", "format": "测评对比", "intent": "做决策",
                         "depth": "中", "topics": ["塔罗"], "confidence": 0.8})
        r3 = await tag_video(llm2, title="x", store=store)
        assert r3.domain not in ("tech", "other")
        assert any(row["label"] == "玄学" for row in store.vocab_rows("domain"))
    finally:
        store.close()


# ----------------------------------------------------------------- 推送
def test_webhook_payload_formats():
    from gaze.notify.webhook import build_payload

    wecom = build_payload("wecom", title="T", text="正文")
    assert wecom["msgtype"] == "markdown"
    assert "正文" in wecom["markdown"]["content"]

    ding = build_payload("dingtalk", title="标题", text="正文")
    assert ding["markdown"]["title"] == "标题"

    slack = build_payload("slack", title="T", text="正文")
    assert slack["text"].startswith("*T*")

    generic = build_payload("generic", title="T", text="正文",
                            stats={"video_count": 3}, items=[{"title": "a"}])
    assert generic["stats"]["video_count"] == 3
    assert generic["items"][0]["title"] == "a"


def test_detect_webhook_format_by_host():
    from gaze.notify.webhook import detect_format

    assert detect_format("https://open.feishu.cn/open-apis/bot/v2/hook/x") == "feishu"
    assert detect_format("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=x") == "wecom"
    assert detect_format("https://oapi.dingtalk.com/robot/send?access_token=x") == "dingtalk"
    assert detect_format("https://hooks.slack.com/services/x") == "slack"
    assert detect_format("https://my-own-receiver.example.com/hook") is None


def test_dingtalk_sign_deterministic_and_optional():
    from gaze.notify.webhook import sign_dingtalk

    u1 = sign_dingtalk("https://example.com/hook?k=1", "secret", timestamp_ms=1700000000000)
    u2 = sign_dingtalk("https://example.com/hook?k=1", "secret", timestamp_ms=1700000000000)
    assert u1 == u2
    assert "timestamp=1700000000000" in u1 and "sign=" in u1
    # 没配密钥就原样返回
    assert sign_dingtalk("https://example.com/hook", "") == "https://example.com/hook"


def test_feishu_sign_fields():
    from gaze.notify.webhook import sign_feishu

    signed = sign_feishu("secret", timestamp_s=1700000000)
    assert signed["timestamp"] == "1700000000"
    assert len(signed["sign"]) > 8
    assert sign_feishu("") == {}


# ----------------------------------------------------------------- 飞书
def test_feishu_normalize_url_accepts_token_or_url():
    from gaze.notify.feishu import normalize_url

    token = "a18aaede-7976-470e-bc27-287028bc0c1d"
    expected = f"https://open.feishu.cn/open-apis/bot/v2/hook/{token}"
    assert normalize_url(token) == expected
    assert normalize_url(expected) == expected
    assert normalize_url("open-apis/bot/v2/hook/" + token) == expected
    assert normalize_url("  " + token + "  ") == expected
    assert normalize_url("") == ""


def test_feishu_sign_is_deterministic():
    from gaze.notify.feishu import sign

    a = sign("secret", timestamp=1700000000)
    b = sign("secret", timestamp=1700000000)
    assert a == b
    assert a["timestamp"] == "1700000000"
    assert len(a["sign"]) > 8
    assert sign("") == {}


def test_feishu_card_structure():
    from gaze.notify.feishu import build_card

    card = build_card(
        date="2026-12-06",
        stats={"video_count": 14, "total_minutes": 60.4, "completion_rate": 0.36,
               "by_domain": [{"label": "科学科普", "share": 0.36}]},
        analysis={"insights": [{"type": "收获", "text": "AAA"}],
                  "themes": [{"name": "主题X", "insight": "BBB"}]},
        report_url="http://127.0.0.1:8787/api/report?date=2026-12-06",
    )
    assert card["msg_type"] == "interactive"
    body = card["card"]
    assert "2026-12-06" in body["header"]["title"]["content"]
    text = json.dumps(body, ensure_ascii=False)
    assert "14 条" in text and "科学科普" in text
    assert "AAA" in text and "主题X" in text
    # 报表按钮
    assert "查看完整日报" in text


def test_feishu_extract_token():
    from gaze.notify.feishu import extract_token

    url = "https://open.feishu.cn/open-apis/bot/v2/hook/abc-123"
    assert extract_token(url) == "abc-123"
    assert extract_token("abc-123") == "abc-123"


@pytest.mark.asyncio
async def test_send_feishu_uses_card(monkeypatch):
    """飞书分支应发 interactive 卡片，且 token 会被补全成完整地址。"""
    import gaze.notify.webhook as wh
    from gaze.config import WebhookSettings

    captured = {}

    class FakeResp:
        status_code = 200
        text = '{"code":0,"msg":"success"}'

        def json(self):
            return {"code": 0, "msg": "success"}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, **k):
            captured["url"] = url
            captured["payload"] = json
            return FakeResp()

    monkeypatch.setattr(wh.httpx, "AsyncClient", FakeClient)
    hook = WebhookSettings(enabled=True, url="abc-123", format="feishu", secret="",
                           mode="summary", timeout=5, report_url="")
    result = await wh.send(hook, title="t", text="x",
                           stats={"date": "2026-12-06", "video_count": 3})
    assert result.ok is True
    assert captured["url"] == "https://open.feishu.cn/open-apis/bot/v2/hook/abc-123"
    assert captured["payload"]["msg_type"] == "interactive"


def test_webhook_message_contains_core_parts():
    from gaze.notify.webhook import build_message

    title, text = build_message(
        date="2026-12-06",
        stats={"video_count": 14, "total_minutes": 60.4, "completion_rate": 0.36,
               "by_domain": [{"label": "科学科普", "share": 0.36}]},
        analysis={"insights": [{"type": "收获", "text": "AAA"}],
                  "themes": [{"name": "主题X", "insight": "BBB"}]},
    )
    assert "2026-12-06" in title
    assert "14 条" in text
    assert "科学科普" in text
    assert "AAA" in text and "主题X" in text


def test_webhook_message_domain_fallback_uses_counts():
    """只有 categories（计数）时，也要算出真实占比，不能显示 0%。"""
    from gaze.notify.webhook import build_message

    _, text = build_message(
        date="2026-12-06",
        stats={"video_count": 3, "total_minutes": 10,
               "categories": {"技术": 2, "生活": 1}},
        analysis={},
    )
    assert "今天主要在看：技术 67% / 生活 33%" in text


@pytest.mark.asyncio
async def test_webhook_detects_feishu_business_error(monkeypatch):
    """飞书失败时 HTTP 仍是 200，只有 code!=0——不能当成功。"""
    import gaze.notify.webhook as wh
    from gaze.config import WebhookSettings

    class FakeResp:
        status_code = 200
        text = '{"code":19001,"msg":"param invalid: incoming webhook access token invalid"}'

        def json(self):
            return {"code": 19001, "msg": "param invalid: incoming webhook access token invalid"}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return FakeResp()

    monkeypatch.setattr(wh.httpx, "AsyncClient", FakeClient)
    hook = WebhookSettings(enabled=True, url="https://x/hook", format="feishu",
                           secret="", mode="summary", timeout=5)
    result = await wh.send(hook, title="t", text="x")
    assert result.ok is False
    assert "19001" in result.detail


@pytest.mark.asyncio
async def test_webhook_success_with_zero_codes(monkeypatch):
    import gaze.notify.webhook as wh
    from gaze.config import WebhookSettings

    class FakeResp:
        status_code = 200
        text = '{"StatusCode":0,"code":0,"msg":"success"}'

        def json(self):
            return {"StatusCode": 0, "code": 0, "msg": "success"}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, *a, **k):
            return FakeResp()

    monkeypatch.setattr(wh.httpx, "AsyncClient", FakeClient)
    hook = WebhookSettings(enabled=True, url="https://x/hook", format="feishu",
                           secret="", mode="summary", timeout=5)
    result = await wh.send(hook, title="t", text="x")
    assert result.ok is True


def test_webhook_config_parse_and_env(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[webhook]\nenabled = true\nurl = "https://example.com/h"\n'
        'format = "wecom"\nmode = "full"\nsecret = "s"\n',
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.webhook.enabled is True
    assert cfg.webhook.format == "wecom"
    assert cfg.webhook.mode == "full"
    assert cfg.webhook.configured is True

    monkeypatch.setenv("GAZE_WEBHOOK_URL", "https://env.example.com/h")
    cfg2 = load_config(cfg_file)
    assert cfg2.webhook.url == "https://env.example.com/h"


@pytest.mark.asyncio
async def test_webhook_send_reports_failure_without_url():
    from gaze.config import WebhookSettings
    from gaze.notify.webhook import send

    hook = WebhookSettings(enabled=True, url="", format="generic", secret="",
                           mode="summary", timeout=5)
    result = await send(hook, title="t", text="x")
    assert result.ok is False
    assert "url" in result.detail.lower() or "未配置" in result.detail


def test_vocab_is_complete():
    vocab = all_vocab()
    assert len(vocab["domains"]) >= 10
    assert any(d["key"] == "education" for d in vocab["domains"])
    assert "learn" in vocab["learning_intents"]


# ----------------------------------------------------------------- 配置
def test_dump_toml_roundtrip():
    """Web 面板保存设置依赖这个写入器，必须能被 tomllib 原样读回。"""
    import tomllib

    from gaze.web.tomlwrite import dump_toml

    data = {
        "general": {"timezone": "Asia/Shanghai", "data_dir": "./data"},
        "llm": {
            "base_url": "https://api.deepseek.com/v1",
            "item_model": "deepseek-chat",
            "temperature": 0.25,
            "vision_model": "",
        },
        "vision": {"enabled": True, "max_frames": 10},
        "digest": {"formats": ["markdown", "html"], "include_trend": False},
    }
    text = dump_toml(data, header="测试")
    assert text.startswith("# 测试")
    parsed = tomllib.loads(text)
    assert parsed["llm"]["temperature"] == 0.25
    assert parsed["vision"]["enabled"] is True
    assert parsed["digest"]["formats"] == ["markdown", "html"]
    assert parsed["digest"]["include_trend"] is False
    assert parsed["general"]["timezone"] == "Asia/Shanghai"


def test_dump_toml_supports_deep_nesting():
    """三层表不能被吞掉——曾导致面板保存一次就丢失 ASR 配置。"""
    import tomllib

    from gaze.web.tomlwrite import dump_toml

    data = {
        "transcript": {
            "prefer": ["cc", "ai"],
            "asr": {
                "backend": "local",
                "local": {"model": "small", "device": "auto"},
                "cloud": {"model": "whisper-1"},
            },
        },
        "webhook": {"enabled": True, "url": "https://x/y"},
    }
    parsed = tomllib.loads(dump_toml(data))
    assert parsed["transcript"]["asr"]["local"]["model"] == "small"
    assert parsed["transcript"]["asr"]["cloud"]["model"] == "whisper-1"
    assert parsed["transcript"]["asr"]["backend"] == "local"
    assert parsed["webhook"]["enabled"] is True


def test_dump_toml_escapes_quotes_and_backslashes():
    import tomllib

    from gaze.web.tomlwrite import dump_toml

    tricky = 'C:\\Users\\test "quoted"'
    text = dump_toml({"general": {"data_dir": tricky}})
    assert tomllib.loads(text)["general"]["data_dir"] == tricky


def test_config_defaults_without_file(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    assert cfg.timezone == "Asia/Shanghai"
    assert cfg.asr.max_duration_sec == DEFAULT_CONFIG["transcript"]["asr"]["local"]["max_duration_sec"]
    assert cfg.llm.api_key == ""


def test_config_respects_gaze_config_path(tmp_path, monkeypatch):
    """CLI 必须和面板读同一个配置文件（容器里配置在挂载目录）。"""
    env_cfg = tmp_path / "env_config.toml"
    env_cfg.write_text('[llm]\nitem_model = "from-env-path"\n', encoding="utf-8")

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GAZE_CONFIG_PATH", str(env_cfg))
    cfg = load_config()
    assert cfg.llm.item_model == "from-env-path"

    # 环境变量指向不存在的文件时，退回默认值而不是报错
    monkeypatch.setenv("GAZE_CONFIG_PATH", str(tmp_path / "missing.toml"))
    cfg2 = load_config()
    assert cfg2.llm.item_model != "from-env-path"


def test_extract_models_handles_shapes():
    from gaze.web.app import _extract_models

    assert _extract_models({"data": [{"id": "b"}, {"id": "a"}]}) == ["a", "b"]
    assert _extract_models([{"model": "x"}]) == ["x"]
    assert _extract_models({"data": ["m1", "m1", "m2"]}) == ["m1", "m2"]
    assert _extract_models({}) == []
    assert _extract_models(None) == []


def test_date_range_is_half_open():
    """左闭右开：6 号 -> 7 号 = 只有 6 号（6 号 00:00 到 7 号 00:00）。"""
    from gaze.web.app import _date_range

    assert _date_range("2026-12-06", "2026-12-07") == ["2026-12-06"]
    assert _date_range("2026-12-05", "2026-12-08") == [
        "2026-12-05", "2026-12-06", "2026-12-07"
    ]
    # 起止相同 = 单日
    assert _date_range("2026-12-06", "2026-12-06") == ["2026-12-06"]
    # 倒序自动交换
    assert _date_range("2026-12-07", "2026-12-05") == ["2026-12-05", "2026-12-06"]
    # 非法日期
    assert _date_range("2026-13-01", "2026-12-06") == []
    # 超长区间截断
    assert len(_date_range("2020-01-01", "2026-12-31")) == 60


def test_config_web_allow_lan(tmp_path: Path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("[web]\nallow_lan = true\nport = 9000\n", encoding="utf-8")
    cfg = load_config(cfg_file)
    assert cfg.allow_lan is True
    assert cfg.web_port == 9000


def test_config_web_defaults_to_localhost(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = load_config()
    assert cfg.allow_lan is False
    assert cfg.web_port == 8787


def test_config_env_override(tmp_path: Path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GAZE_LLM_API_KEY", "sk-test")
    monkeypatch.setenv("BILI_SESSDATA", "sess")
    cfg = load_config()
    assert cfg.llm.api_key == "sk-test"
    assert cfg.bilibili.has_login
    assert "SESSDATA=sess" in cfg.bilibili.cookie_header()


def test_config_file_overrides_and_relative_data_dir(tmp_path: Path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        '[general]\ndata_dir = "./data"\ntimezone = "UTC"\n'
        '[llm]\nitem_model = "m1"\n[digest]\nmax_videos_per_day = 5\n',
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.data_dir == (tmp_path / "data").resolve()
    assert cfg.timezone == "UTC"
    assert cfg.llm.item_model == "m1"
    assert cfg.digest.max_videos_per_day == 5
    # 未写的段落仍取默认值
    assert cfg.vision.max_frames == 20


# ----------------------------------------------------------------- 端到端
class FakeLLM:
    """假模型：根据提示词内容返回固定结构的 JSON。"""

    def __init__(self):
        self.usage = Usage()
        self.settings = type("S", (), {"vision_model": "", "item_model": "fake"})()

    @property
    def has_vision(self) -> bool:
        return False

    async def chat_json(self, messages, **kwargs):
        prompt = messages[-1]["content"]
        text = prompt if isinstance(prompt, str) else str(prompt)
        if "第 1/2 段" in text or "提炼这一段" in text:
            data = {"points": ["分段要点"], "topics": ["主题"],
                    "numbers": ["42"], "quotable": "金句"}
        elif "整体分析" in text or "客观统计" in text:
            data = {
                "overview_md": "## 假模型概览\n今天学习了很多。",
                "themes": [{"name": "技术", "items": ["A"], "insight": "有收获"}],
                "insights": [{"type": "收获", "text": "学到了 RAG"}],
                "highlights": [],
                "ads_note": "",
            }
        else:
            data = {
                "one_liner": "假模型一句话",
                "summary": "假模型摘要",
                "key_points": ["点1", "点2"],
                "tags": ["假标签"],
                "category": "技术",
                "quality_score": 8.0,
                "sentiment": "正面",
                "action_items": [],
                "evidence_quality": "strong",
                "claims_to_verify": [],
            }
        self.usage.add(Usage(prompt_tokens=100, completion_tokens=50))
        return data, None

    async def chat(self, *a, **kw):  # pragma: no cover - 仅满足接口
        raise NotImplementedError


class FakeBili:
    stop_requested = False

    def __init__(self, subtitle_text: str):
        self.subtitle_text = subtitle_text
        self.calls = 0

    async def fetch_video_meta(self, bvid):
        return {"bvid": bvid, "aid": 1, "title": f"标题{bvid}", "up_name": "UP",
                "duration": 1200, "desc": "简介", "tags": ["T"], "category": "技术",
                "stat": {}, "pages": [], "cid": 1, "cover_url": ""}

    async def fetch_subtitles(self, bvid, **kw):
        self.calls += 1
        if not self.subtitle_text:
            return None
        return SubtitleResult(text=self.subtitle_text, segments=[
            {"start": 0, "end": 30, "text": self.subtitle_text[:50]}],
            language="ai-zh", source="ai", coverage=0.8)


@pytest.mark.asyncio
async def test_end_to_end_with_fake_backends(tmp_path: Path):
    from gaze.service import DigestService

    cfg = load_config(overrides={
        "general": {"data_dir": str(tmp_path)},
        "llm": {"api_key": "test-key", "vision_model": ""},
        "vision": {"enabled": False},
    })
    cfg.ensure_dirs()
    store = Store(cfg.db_path)
    store.upsert_events([_event("BVaaa", 9), _event("BVbbb", 10)])

    bili = FakeBili("这是一段足够长的字幕内容。" * 60)
    service = DigestService(cfg, store=store, bili=bili, llm=FakeLLM())
    result = await service.run(date="2026-12-06", ingest=False, force=True)

    assert result["processed"] == 2
    assert not result["failed"]
    written = result["files"]
    assert Path(written["markdown"]).exists()
    assert Path(written["html"]).exists()
    md = Path(written["markdown"]).read_text(encoding="utf-8")
    assert "假模型一句话" in md
    assert "假模型概览" in md

    # 重跑应跳过已完成的条目（幂等 / 断点续跑）
    again = await service.process_day("2026-12-06")
    assert again.processed == 0
    assert again.skipped == 2
    store.close()


@pytest.mark.asyncio
async def test_pipeline_degrades_without_transcript(tmp_path: Path):
    from gaze.service import DigestService

    cfg = load_config(overrides={
        "general": {"data_dir": str(tmp_path)},
        "llm": {"api_key": "test-key"},
        "vision": {"enabled": False},
    })
    cfg.ensure_dirs()
    store = Store(cfg.db_path)
    store.upsert_events([_event("BVccc", 9)])
    service = DigestService(cfg, store=store, bili=FakeBili(""), llm=FakeLLM())
    summary = await service.process_day("2026-12-06")
    assert summary.processed == 1
    got = store.get_video_digest("BVccc")
    assert got is not None
    assert got["status"] == "done"
    store.close()


@pytest.mark.asyncio
async def test_failing_item_does_not_break_the_day(tmp_path: Path):
    from gaze.service import DigestService

    class BoomLLM(FakeLLM):
        async def chat_json(self, messages, **kwargs):
            raise RuntimeError("上游炸了")

    cfg = load_config(overrides={
        "general": {"data_dir": str(tmp_path)},
        "llm": {"api_key": "test-key"},
        "vision": {"enabled": False},
    })
    cfg.ensure_dirs()
    store = Store(cfg.db_path)
    store.upsert_events([_event("BVddd", 9)])
    service = DigestService(cfg, store=store, bili=FakeBili("字幕" * 200), llm=BoomLLM())
    summary = await service.process_day("2026-12-06")
    assert summary.processed == 1           # 局部降级而不是整条失败
    got = store.get_video_digest("BVddd")
    assert got["status"] == "partial"
    assert "上游炸了" in got["error"]
    store.close()
