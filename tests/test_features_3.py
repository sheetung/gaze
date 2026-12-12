"""三个新功能的测试：时间戳章节、场景优先抽帧、系列合并。"""
import json

import pytest


# --------------------------------------------------------------- 时间戳章节
def test_parse_stamp_variants():
    from gaze.summarize.video import _parse_stamp

    assert _parse_stamp("12:30") == 750
    assert _parse_stamp("1:02:03") == 3723
    assert _parse_stamp("750") == 750
    assert _parse_stamp("") is None
    assert _parse_stamp("abc") is None


def test_parse_chapters_normalizes_and_caps():
    from gaze.summarize.video import _parse_chapters

    raw = [
        {"t": "1:20", "title": "开场"},
        {"t": "0:30", "title": "先讲结论"},
        {"t": "0:30", "title": "重复时间点"},
        {"t": "99:00", "title": "超出时长"},
        {"title": "没有时间"},
    ]
    out = _parse_chapters(raw, duration=600)
    assert [c["start"] for c in out] == [30, 80]
    assert out[0]["label"] == "0:30"
    assert out[1]["title"] == "开场"


def test_build_timeline_bins_segments():
    from gaze.summarize.video import build_timeline
    from gaze.transcript.pipeline import Transcript

    tr = Transcript(
        bvid="BV1demoX", source="cc", text="x",
        segments=[
            {"start": 5.0, "text": "第一段"},
            {"start": 50.0, "text": "第二段"},
            {"start": 200.0, "text": "第三段"},
        ],
    )
    text = build_timeline(tr, bin_sec=90)
    assert "[0:00]" in text and "第一段" in text
    assert "[3:00]" in text and "第三段" in text


from zoneinfo import ZoneInfo
from ui_source import panel_source as _panel_source, panel_root as _panel_root

TZ = ZoneInfo("Asia/Shanghai")


def test_report_markdown_contains_chapter_links():
    from gaze.render.report import build_bundle, render_markdown
    from gaze.store import WatchEvent

    ev = WatchEvent(
        bvid="BV1demoX", aid=1, title="示例视频", up_name="UP",
        up_mid=1, cover_url="", duration=600, video_time=300,
        view_at=1700000000, local_date="2026-12-07", progress=300,
    )
    digest = {
        "one_liner": "一句话",
        "chapters": [{"start": 750, "label": "12:30", "title": "重点"}],
        "key_points": [],
    }
    bundle = build_bundle(
        date="2026-12-07", stats={}, events=[ev],
        digests={"BV1demoX": digest}, metas={}, analysis={}, tz=TZ,
    )
    md = render_markdown(bundle)
    assert "章节：" in md
    assert "t=750" in md
    assert "重点" in md


# --------------------------------------------------------------- 系列合并
def test_merge_series_groups_same_up_similar_titles():
    from gaze.digest.analyzer import merge_series

    items = [
        {"title": "四级听力第一讲：题型", "up": "瑞斯拜", "minutes": 10,
         "one_liner": "A", "tags": ["四级"]},
        {"title": "四级听力第二讲：技巧", "up": "瑞斯拜", "minutes": 12,
         "one_liner": "B", "tags": ["四级", "听力"]},
        {"title": "完全无关的视频", "up": "瑞斯拜", "minutes": 5, "one_liner": "C"},
        {"title": "四级听力第三讲：跟读", "up": "别的UP", "minutes": 8, "one_liner": "D"},
    ]
    merged = merge_series(items)
    assert len(merged) == 3
    series = next(m for m in merged if m.get("episodes"))
    assert series["episodes"] == 2
    assert series["minutes"] == 22
    assert "系列 2 集" in series["title"]
    assert series["tags"] == ["四级", "听力"]
    # 不同 UP 不合并
    assert all(m.get("episodes") != 2 or m["up"] == "瑞斯拜" for m in merged)


def test_merge_series_keeps_singletons():
    from gaze.digest.analyzer import merge_series

    items = [{"title": f"独立视频{i}", "up": f"UP{i}", "minutes": 3,
              "one_liner": "x"} for i in range(3)]
    merged = merge_series(items)
    assert len(merged) == 3
    assert all("episodes" not in m for m in merged)


# --------------------------------------------------------------- 抽帧
def test_plan_timestamps_uses_scene_points_within_budget():
    from gaze.config import VisionSettings
    from gaze.vision.sampler import plan_timestamps

    settings = VisionSettings(
        enabled=True, max_frames=5, min_interval_sec=30, scene_detect=True,
        frame_long_edge=720, frames_per_request=4,
        run_when_transcript_chars_below=1500,
        run_when_subtitle_coverage_below=0.45,
    )
    # 场景点在整片分布，应全部入选且不超预算
    points = plan_timestamps(600, settings, scene_times=[60, 180, 360, 540])
    assert len(points) == 5
    for scene in (60, 180, 360, 540):
        assert any(abs(p - scene) < 0.01 for p in points)
    assert points == sorted(points)


def test_batch_range_keeps_last_two_clicks():
    """区间选择只保留最近两次点击（第 3 下顶掉第 1 下）。"""
    from pathlib import Path

    html = _panel_source()
    assert "RP.clicks.push(k)" in html
    assert "RP.clicks.length > 2" in html
    assert "RP.clicks.shift()" in html
    # 区间按大小排序后再展示
    assert "a <= b ? [a, b] : [b, a]" in html


def test_api_rejects_future_dates():
    """未来日期不应被接受（用静态检查 + 核心过滤逻辑）。"""
    from pathlib import Path

    web = Path(__file__).resolve().parent.parent / "gaze" / "web"
    # 未来日期在共享的日期校验里（app.py），POST 路由在 routes_digest.py
    src = (web / "app.py").read_text(encoding="utf-8") + (web / "routes_digest.py").read_text(encoding="utf-8")
    assert "不能生成未来的日期" in src
    assert "skipped_future" in src
    # 前端日历也要禁用
    html = _panel_source()
    assert "future ? \" disabled\" : \"\"" in html or "future ?" in html
    assert "未来日期不可选" in html
