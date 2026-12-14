"""针对 Token 优化改动的单元测试：去重字幕、前缀排序、动态输出预算、内联打标、实际观看过滤。"""

from __future__ import annotations

import asyncio
import json

from gaze.config import load_config
from gaze.llm.client import LLMResponse, Usage
from gaze.service import DigestService
from gaze.store import Store, WatchEvent
from gaze.summarize.video import (
    CHUNK_PROMPT,
    FALLBACK_PROMPT,
    FINAL_PROMPT,
    VideoSummarizer,
    _dynamic_target_chars,
    build_timestamped_text,
)
from gaze.transcript.pipeline import Transcript


class _FakeLLM:
    has_vision = False

    def __init__(self, responses: list[dict]):
        self.responses = list(responses)
        self.calls: list[dict] = []
        self.usage = Usage()
        self.settings = load_config().llm
        self.settings.api_key = "sk-test"

    async def chat_json(
        self,
        messages,
        *,
        model=None,
        temperature=None,
        max_tokens=None,
        retries=4,
        repair_attempts=1,
    ):
        self.calls.append(
            {
                "messages": messages,
                "model": model,
                "max_tokens": max_tokens,
            }
        )
        payload = self.responses.pop(0)
        usage = Usage(prompt_tokens=100, completion_tokens=50)
        self.usage.add(usage)
        return payload, LLMResponse(text=json.dumps(payload, ensure_ascii=False), usage=usage)


class _FakeBili:
    stop_requested = False

    async def fetch_video_meta(self, bvid: str):
        return {
            "bvid": bvid,
            "aid": 1001,
            "cid": 2001,
            "title": "Python 性能优化实战",
            "up_name": "测试UP",
            "duration": 240,
            "desc": "介绍如何省 token 和提速",
            "tags": ["Python", "性能优化"],
            "category": "科技",
            "stat": {"view": 12000},
        }

    async def fetch_subtitles_with_note(self, bvid: str, cid=None, aid=None):
        return None, "无字幕"


def test_short_transcript_inlines_timestamps_without_duplicate_timeline():
    seg1 = "开场白讲解背景，包含足够多细节描述以达到有效字幕长度要求，确保系统识别为完整可用字幕。"
    seg2 = "第二句细节内容继续补充说明性能瓶颈的常见来源以及缓存命中的重要性。"
    seg3 = "一分钟后的关键结论指出重复发送提示词与重复时间轴是最大的输入 Token 浪费。"
    segments = [
        {"start": 0.0, "end": 15.0, "text": seg1},
        {"start": 30.0, "end": 55.0, "text": seg2},
        {"start": 65.0, "end": 90.0, "text": seg3},
    ]
    tr = Transcript(
        bvid="BV1demo411c7m",
        source="cc",
        text=f"{seg1}{seg2}{seg3}",
        segments=segments,
        coverage=0.95,
    )
    stamped = build_timestamped_text(tr, interval_sec=60)
    assert "[0:00]" in stamped
    assert "[1:05]" in stamped
    assert stamped.count("开场白讲解背景") == 1

    llm = _FakeLLM(
        [
            {
                "one_liner": "讲了性能优化核心方法",
                "summary": "详细说明",
                "key_points": ["要点1"],
                "chapters": [{"t": "0:00", "title": "背景"}],
                "tags": ["Python"],
                "category": "技术",
                "quality_score": 8.0,
                "sentiment": "正面",
                "action_items": [],
                "evidence_quality": "strong",
                "claims_to_verify": [],
            }
        ]
    )
    summarizer = VideoSummarizer(llm, llm.settings)
    res = asyncio.run(
        summarizer.summarize(
            meta={"title": "Python 优化", "duration": 240},
            transcript=tr,
            watched_seconds=200,
        )
    )
    assert len(llm.calls) == 1
    user_msg = llm.calls[0]["messages"][1]["content"]
    # 短字幕不应被塞进 timeline 再重复发送一次
    assert user_msg.count("开场白讲解背景") == 1
    assert "字幕正文已内置时间戳" in user_msg
    assert res.one_liner == "讲了性能优化核心方法"


def test_prompts_place_static_schema_before_dynamic_content():
    assert CHUNK_PROMPT.index('"points"') < CHUNK_PROMPT.index("{text}")
    assert FINAL_PROMPT.index("# 输出要求") < FINAL_PROMPT.index("# 视频信息")
    assert FINAL_PROMPT.index('"claims_to_verify"') < FINAL_PROMPT.index("{chunk_points}")
    assert FALLBACK_PROMPT.index("# 输出要求") < FALLBACK_PROMPT.index("# 视频信息")
    assert FALLBACK_PROMPT.index('"claims_to_verify"') < FALLBACK_PROMPT.index("{title}")


def test_dynamic_target_chars_scales_by_duration():
    assert _dynamic_target_chars(0, 1200) == 1200
    assert _dynamic_target_chars(180, 1200) == 350
    assert _dynamic_target_chars(600, 1200) == 700
    assert _dynamic_target_chars(1800, 1200) == 1200
    assert _dynamic_target_chars(180, 250) == 250


def test_inline_taxonomy_skips_second_tagging_llm_call(tmp_path):
    cfg = load_config(
        overrides={
            "general": {"data_dir": str(tmp_path)},
            "llm": {"api_key": "sk-test"},
        }
    )
    store = Store(cfg.db_path)
    store.upsert_events(
        [
            WatchEvent(
                bvid="BV1demo0001",
                aid=1001,
                title="Python 性能优化实战",
                up_name="测试UP",
                up_mid=10,
                cover_url="",
                duration=240,
                video_time=210,
                view_at=1700000000,
                local_date="2026-12-10",
                progress=210,
            )
        ]
    )
    store.save_transcript(
        "BV1demo0001",
        source="cc",
        language="zh",
        text="这是一段足够长的字幕正文" * 20,
        segments=[{"start": 0, "end": 200, "text": "这是一段足够长的字幕正文" * 20}],
        coverage=0.9,
        notes="ok",
    )

    llm = _FakeLLM(
        [
            {
                "one_liner": "通过合并请求减少 LLM 开销",
                "summary": "详细说明",
                "key_points": ["要点A"],
                "chapters": [],
                "tags": ["Python"],
                "category": "技术",
                "quality_score": 8.5,
                "sentiment": "正面",
                "action_items": [],
                "evidence_quality": "strong",
                "claims_to_verify": [],
                "taxonomy": {
                    "domain": "编程开发",
                    "format": "教程教学",
                    "intent": "学技能",
                    "depth": "中",
                    "topics": ["Python", "Token优化"],
                    "confidence": 0.92,
                },
            }
        ]
    )
    service = DigestService(cfg, store=store, bili=_FakeBili(), llm=llm)
    summary = asyncio.run(service.process_day("2026-12-10"))

    assert summary.processed == 1
    assert len(llm.calls) == 1  # 总结 + 打标一次完成，不再发第 2 次请求
    saved_tags = store.get_video_tags("BV1demo0001")
    assert saved_tags is not None
    assert saved_tags["domain"] == "dev"
    assert saved_tags["intent"] == "learn"
    assert "Token优化" in saved_tags["topics"]


def test_skip_watched_under_sec_skips_short_watch_but_keeps_unknown(tmp_path):
    cfg = load_config(
        overrides={
            "general": {"data_dir": str(tmp_path)},
            "llm": {"api_key": "sk-test"},
            "digest": {"skip_under_sec": 15, "skip_watched_under_sec": 30},
        }
    )
    store = Store(cfg.db_path)
    store.upsert_events(
        [
            WatchEvent(
                bvid="BV1demo0003",
                aid=1,
                title="长视频但只看8秒划走",
                up_name="UP1",
                up_mid=1,
                cover_url="",
                duration=1800,
                video_time=8,
                view_at=1700000100,
                local_date="2026-12-10",
                progress=8,
            ),
            WatchEvent(
                bvid="BV1demo0004",
                aid=2,
                title="观看时长未知的视频",
                up_name="UP2",
                up_mid=2,
                cover_url="",
                duration=600,
                video_time=0,
                view_at=1700000200,
                local_date="2026-12-10",
                progress=0,
            ),
        ]
    )

    llm = _FakeLLM(
        [
            {
                "one_liner": "未知观看时长保留处理",
                "summary": "浅层总结",
                "key_points": ["信息1"],
                "chapters": [],
                "tags": ["测试"],
                "category": "其他",
                "quality_score": 5.0,
                "sentiment": "中性",
                "action_items": [],
                "evidence_quality": "weak",
                "claims_to_verify": [],
                "taxonomy": {
                    "domain": "科技数码",
                    "format": "资讯新闻",
                    "intent": "获取信息",
                    "depth": "浅",
                    "topics": ["测试"],
                    "confidence": 0.7,
                },
            }
        ]
    )
    service = DigestService(cfg, store=store, bili=_FakeBili(), llm=llm)
    summary = asyncio.run(service.process_day("2026-12-10"))

    assert summary.skipped == 1
    assert summary.processed == 1
    assert len(llm.calls) == 1
    assert llm.calls[0]["max_tokens"] == min(cfg.llm.max_tokens, 2048)
    assert store.get_video_digest("BV1demo0003") is None
    assert store.get_video_digest("BV1demo0004") is not None
