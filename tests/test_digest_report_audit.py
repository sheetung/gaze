"""Regression tests for daily analysis reuse and exported watch statistics."""

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from gaze.config import load_config
from gaze.llm.client import LLMClient, Usage
from gaze.service import DigestService
from gaze.store import Store, WatchEvent


DATE = "2026-12-06"
TZ = ZoneInfo("Asia/Shanghai")
VIEW_AT = int(datetime(2026, 12, 6, 9, tzinfo=TZ).timestamp())
EVENT = WatchEvent("BVtest", 1, "测试视频", "UP", 1, "", 600, 300, VIEW_AT, DATE)


class FakeLLM:
    def __init__(self):
        self.usage = Usage()
        self.overview_calls = []
        self.trend_calls = []

    async def chat_json(self, messages, **kwargs):
        prompt = messages[-1]["content"]
        if "客观统计" in prompt:
            self.overview_calls.append((prompt, kwargs["model"]))
            return {
                "overview_md": f"分析 {len(self.overview_calls)}",
                "ads_note": "推广提示示例",
                "highlights": [{"title": "测试视频", "why": "示例"}],
            }, None
        self.trend_calls.append(prompt)
        return {"trend_md": f"趋势 {len(self.trend_calls)}"}, None


@pytest.fixture
def service(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    cfg = load_config(overrides={
        "general": {"data_dir": str(tmp_path), "timezone": "Asia/Shanghai"},
        "llm": {"api_key": "test", "digest_model": "test-digest"},
        "render": {"inline_thumbnails": False},
    })
    with Store(cfg.db_path) as store:
        store.upsert_events([EVENT])
        store.save_video_digest(EVENT.bvid, {"status": "done", "one_liner": "旧要点"})
        yield DigestService(cfg, store=store, bili=object(), llm=FakeLLM())


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', [2048, 4096])
async def test_overview_truncation_retry_and_cache(service, limit):
    requests, logs = [], []
    service.bili = SimpleNamespace(stop_requested=False)
    service.config.llm.max_tokens = limit

    def handle(request):
        requests.append(json.loads(request.content))
        content = ['{"overview_md":"incomplete', '{"overview_md":"incomplete',
                   '{"overview_md":"  "}', '{"overview_md":"精简概览"}'][len(requests)-1]
        return httpx.Response(200, json={
            'choices': [{'finish_reason': 'length' if len(requests) <= 2 else 'stop',
                         'message': {'content': content}}],
            'usage': {'prompt_tokens': 125, 'completion_tokens': limit if len(requests) <= 2 else 70},
        })

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        service._llm = LLMClient(service.config.llm, client=http, on_event=logs.append)
        first = await service.build_report(DATE)
        assert '本地统计' in first['analysis']['overview_md']
        assert service.store.get_daily_digest(DATE)['status'] == 'partial'
        assert len(requests) == 2 and any('JSON 重试失败' in msg for msg in logs)
        assert (await service.process_day(DATE)).skipped == 1
        second = await service.build_report(DATE)
        assert second['analysis']['overview_md'] == '精简概览'
        assert service.store.get_daily_digest(DATE)['status'] == 'done'
        assert (await service.build_report(DATE))['analysis'] == second['analysis']
        assert len(requests) == 4 and any('JSON 缺少必要正文' in msg for msg in logs)
        assert all(p['max_tokens'] == limit and p['model'] == 'test-digest' for p in requests)
        normal, brief = [p['messages'][-1]['content'] for p in requests[:2]]
        assert '500-700' in normal and '500-700' not in brief
        assert '旧要点' in brief and 'incomplete' not in brief and len(brief) < len(normal)


@pytest.mark.asyncio
async def test_daily_digest_cache_reuses_analysis_across_service_instances(service):
    initial = await service.build_report(DATE)
    llm = FakeLLM()
    with Store(service.config.db_path) as reopened:
        another = DigestService(service.config, store=reopened, bili=object(), llm=llm)
        cached = await another.build_report(DATE)

    assert not llm.overview_calls
    assert cached["analysis"] == initial["analysis"]
    assert cached["stats"] == initial["stats"]
    assert "_analysis_cache" not in cached["stats"]
    md = Path(cached["files"]["markdown"]).read_text(encoding="utf-8")
    assert "推广提示示例" in md


@pytest.mark.asyncio
async def test_daily_digest_cache_refreshes_after_progress_update(service):
    before = await service.build_report(DATE)
    service.store.upsert_events([replace(EVENT, video_time=540)])
    after = await service.build_report(DATE)

    assert before["stats"]["total_minutes"] == 5
    assert after["stats"]["total_minutes"] == 9
    assert after["stats"]["completion_rate"] == 1
    assert after["analysis"]["overview_md"] == "分析 2"
    assert service.store.get_video_digest(EVENT.bvid)["one_liner"] == "旧要点"


@pytest.mark.asyncio
async def test_daily_digest_cache_refreshes_if_only_item_summary_changes(service):
    before = await service.build_report(DATE)
    service.store.save_video_digest(EVENT.bvid, {"status": "done", "one_liner": "新要点"})
    after = await service.build_report(DATE)

    assert after["stats"] == before["stats"]
    assert after["analysis"]["overview_md"] == "分析 2"
    assert "新要点" in service._llm.overview_calls[-1][0]


@pytest.mark.asyncio
async def test_daily_digest_cache_refreshes_after_trend_history_or_settings_change(service):
    service.config.digest.include_trend = True
    prior_date = (datetime.fromisoformat(DATE) - timedelta(days=1)).date().isoformat()
    service.store.upsert_events([
        replace(EVENT, view_at=VIEW_AT - 86400, local_date=prior_date),
    ])
    first = await service.build_report(DATE)
    assert first["analysis"]["trends"] == {}
    assert len(service._llm.trend_calls) == 0
    assert len(service._llm.overview_calls) == 1

    second = await service.build_report(DATE)
    assert second["analysis"]["overview_md"] == "分析 1"
    assert len(service._llm.trend_calls) == 0
    assert len(service._llm.overview_calls) == 1


@pytest.mark.asyncio
async def test_daily_digest_cache_refreshes_for_model_and_explicit_force(service):
    await service.build_report(DATE)
    service.config.llm.digest_model = "new-model"
    await service.build_report(DATE)
    await service.build_report(DATE, force=True)

    assert [model for _, model in service._llm.overview_calls] == [
        "test-digest", "new-model", "new-model",
    ]


@pytest.mark.asyncio
async def test_legacy_cache_misses_and_no_key_does_not_export_stale_analysis(service):
    service.store.save_daily_digest(DATE, {"status": "done", "overview_md": "旧分析"})
    after = await service.build_report(DATE)
    assert after["analysis"]["overview_md"] == "分析 1"

    service.config.llm.api_key = ""
    service.store.upsert_events([replace(EVENT, video_time=540)])
    without_key = await service.build_report(DATE)
    assert without_key["analysis"]["overview_md"] == ""
    assert without_key["stats"]["total_minutes"] == 9
    assert len(service._llm.overview_calls) == 1


@pytest.mark.asyncio
async def test_exports_label_estimates_and_explain_the_counting_rules(service):
    report = await service.build_report(DATE)
    html = Path(report["files"]["html"]).read_text(encoding="utf-8")
    md = Path(report["files"]["markdown"]).read_text(encoding="utf-8")

    for content in (html, md):
        assert "总观看时长（估算）" in content
        assert "估算完播率" in content
        assert "最长观看时段（估算）" in content
        assert "片长 85%" in content
        assert "间隔超过 30 分钟" in content
        assert "不是实际播放计时" in content
        assert "估算观看 " in content
        assert "估算进度 " in content
    assert "估算观看 5.0 分钟 · 估算进度 50%" in md
    assert "每条至少 1 分钟" in html
