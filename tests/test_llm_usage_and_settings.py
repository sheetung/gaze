"""验证大模型用量持久统计、分阶段详细日志，以及「过滤与输出」设置项。"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import patch

import httpx
from ui_source import panel_source

from gaze.config import load_config
from gaze.llm.client import LLMClient
from gaze.store import Store
from gaze.web import app as web_app


def test_store_llm_usage_recording_and_summary(tmp_path):
    store = Store(tmp_path / "digest.sqlite3")
    store.record_llm_usage(
        local_date="2026-12-12",
        model="deepseek-chat",
        stage="item",
        prompt_tokens=1200,
        completion_tokens=300,
        total_tokens=1500,
        duration_ms=2100,
        retries=0,
    )
    store.record_llm_usage(
        local_date="2026-12-12",
        model="deepseek-reasoner",
        stage="digest",
        prompt_tokens=800,
        completion_tokens=400,
        total_tokens=1200,
        duration_ms=3200,
        retries=1,
    )
    store.record_llm_usage(
        local_date="2026-12-08",
        model="deepseek-chat",
        stage="item",
        prompt_tokens=500,
        completion_tokens=100,
        total_tokens=600,
        duration_ms=900,
        retries=0,
    )

    summary = store.llm_usage_summary("2026-12-12", days=14)
    assert summary["today"] == {
        "calls": 2,
        "prompt_tokens": 2000,
        "completion_tokens": 700,
        "total_tokens": 2700,
    }
    assert summary["days_7"]["calls"] == 3
    assert summary["days_7"]["total_tokens"] == 3300
    assert summary["all_time"]["total_tokens"] == 3300
    assert summary["by_model"][0]["model"] == "deepseek-chat"
    assert summary["by_model"][0]["total_tokens"] == 2100
    assert [d["date"] for d in summary["recent_days"]] == ["2026-12-12", "2026-12-08"]
    store.close()


def test_llm_client_emits_retry_events_and_usage():
    attempts = {"n": 0}
    events: list[str] = []
    usages: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        attempts["n"] += 1
        if attempts["n"] == 1:
            return httpx.Response(429, headers={"retry-after": "0.01"}, text="rate limit")
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": '{"ok": true}'}}],
                "usage": {"prompt_tokens": 42, "completion_tokens": 18},
            },
        )

    cfg = load_config(overrides={"llm": {"api_key": "sk-test"}}).llm

    async def _run():
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as hc:
            client = LLMClient(
                cfg,
                client=hc,
                on_event=events.append,
                on_usage=usages.append,
            )
            return await client.chat([{"role": "user", "content": "hi"}], retries=2)

    resp = asyncio.run(_run())
    assert resp.usage.total == 60
    assert any("触发限流" in e and "HTTP 429" in e for e in events)
    assert len(usages) == 1
    assert usages[0]["total_tokens"] == 60
    assert usages[0]["retries"] == 1


def test_web_config_render_html_and_skip_watched_roundtrip(tmp_path):
    cfg = load_config(overrides={"general": {"data_dir": str(tmp_path)}})
    cfg.ensure_dirs()
    raw: dict = {}

    def _fake_read():
        return dict(raw)

    def _fake_write(data):
        raw.clear()
        raw.update(data)

    with patch.object(web_app, "_read_raw_config", _fake_read), \
            patch.object(web_app, "_write_config", _fake_write):
        web_app._apply_settings(
            {
                "digest": {
                    "skip_under_sec": 20,
                    "skip_watched_under_sec": 35,
                    "max_videos_per_day": 45,
                    "include_trend": False,
                },
                "render": {"render_html": False},
            },
            cfg,
        )

    assert raw["digest"]["skip_under_sec"] == 20
    assert raw["digest"]["skip_watched_under_sec"] == 35
    assert raw["render"]["formats"] == ["markdown"]

    cfg_off = load_config(
        overrides={
            "general": {"data_dir": str(tmp_path)},
            "digest": raw["digest"],
            "render": raw["render"],
        }
    )
    payload = web_app._config_payload(cfg_off)
    assert payload["digest"]["skip_under_sec"] == 20
    assert payload["digest"]["skip_watched_under_sec"] == 35
    assert payload["render"]["render_html"] is False


def test_ui_contains_usage_panel_and_simplified_digest_settings():
    src = panel_source()
    assert 'id="llmUsageKpi"' in src
    assert 'id="llmUsageDetail"' in src
    assert "./api/llm/usage" in src
    assert all(name not in src for name in ('skipUnderSec','skipWatchedUnderSec','maxVideos','过滤与输出'))
    assert 'id="renderHtml"' in src
    assert 'id="btnStopJob"' in src
    assert "./api/job/cancel" in src
    assert "syncRawLinkUI()" in src
    assert 'id="window"' not in src
    assert 'id="includeTrend"' not in src
    assert "function fmtTokens(" in src
    assert "usage-table-wrap" in src


def test_parse_retry_after_caps_large_and_rejects_nan():
    from gaze.llm.client import MAX_RETRY_AFTER_SEC, parse_retry_after

    assert parse_retry_after("3600") == MAX_RETRY_AFTER_SEC
    assert parse_retry_after("nan") is None
    assert parse_retry_after("inf") is None
    assert parse_retry_after("-5") == 0.0


def test_circuit_breaker_and_resume_from_checkpoint(tmp_path):
    from gaze.service import DigestService
    from gaze.store import WatchEvent

    cfg = load_config(
        overrides={
            "general": {"data_dir": str(tmp_path)},
            "bilibili": {"max_concurrency": 1},
            "llm": {"api_key": "sk-test"},
            "vision": {"enabled": False},
        }
    )
    store = Store(cfg.db_path)
    events = [
        WatchEvent(
            bvid=f"BV1test0000{i}",
            aid=i,
            title=f"视频 {i}",
            up_name="UP",
            up_mid=1,
            cover_url="",
            duration=240,
            video_time=200,
            view_at=1700000000 + i * 10,
            local_date="2026-12-10",
            progress=200,
        )
        for i in range(1, 6)
    ]
    store.upsert_events(events)

    class _FakeBili:
        stop_requested = False

        async def fetch_video_meta(self, bvid):
            return {"bvid": bvid, "title": bvid, "up_name": "UP", "duration": 240, "tags": [], "desc": "", "stat": {}}

        async def fetch_subtitles_with_note(self, bvid, cid=None, aid=None):
            return None, "无字幕"

    class _FlakyLLM:
        has_vision = False

        def __init__(self, fail_after: int | None = None, fail_msg: str = "LLM 请求失败 HTTP 401"):
            self.calls = 0
            self.fail_after = fail_after
            self.fail_msg = fail_msg
            self.usage = type("U", (), {"as_dict": lambda s: {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}})()
            self.settings = cfg.llm

        async def chat_json(self, messages, **kwargs):
            self.calls += 1
            if self.fail_after is not None and self.calls > self.fail_after:
                raise RuntimeError(self.fail_msg)
            payload = {
                "one_liner": "正常总结",
                "summary": "详细说明",
                "key_points": ["要点"],
                "chapters": [],
                "tags": ["测试"],
                "category": "其他",
                "quality_score": 7.0,
                "sentiment": "中性",
                "action_items": [],
                "evidence_quality": "weak",
                "claims_to_verify": [],
                "taxonomy": {"domain": "科技数码", "format": "资讯新闻", "intent": "获取信息", "depth": "浅", "topics": ["测试"], "confidence": 0.8},
            }
            return payload, type("R", (), {"usage": None})()

    # 第 1 轮：第 1 条成功，第 2~3 条触发 fatal 401 → 连续 2 次熔断停止（第 4~5 条根本不发起调用）
    llm1 = _FlakyLLM(fail_after=1)
    svc1 = DigestService(cfg, store=store, bili=_FakeBili(), llm=llm1)
    s1 = asyncio.run(svc1.process_day("2026-12-10"))
    assert llm1.calls == 3
    assert "HTTP 401" in s1.circuit_broken
    assert store.get_video_digest("BV1test00001")["status"] == "done"
    assert store.get_video_digest("BV1test00004") is None

    # 第 2 轮（不带 force）：第 1 条已 done 自动跳过，只从第 2 条继续补跑剩余 4 条
    llm2 = _FlakyLLM(fail_after=None)
    svc2 = DigestService(cfg, store=store, bili=_FakeBili(), llm=llm2)
    s2 = asyncio.run(svc2.process_day("2026-12-10", force=False))
    assert s2.skipped == 1
    assert s2.processed == 4
    assert llm2.calls == 4
    store.close()
