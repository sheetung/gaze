"""真实编排、取帧及 HTTP 重试路径，所有上游均为本地替身。"""

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from gaze.config import _ENV_OVERRIDES, load_config
from gaze.fetch.bilibili import RiskControlError
from gaze.llm.client import LLMClient
from gaze.progress import ProgressEvent, current_item, current_progress
from gaze.service import DigestService
from gaze.store import Store, WatchEvent

DAY = "2026-12-01"
PRIVATE = "https://secret.example/secret?key=private-text"


class Frames:
    def __init__(self):
        self.calls = []

    async def fetch(self, bvid, timestamps, out_dir):
        self.calls.append(bvid)
        path = out_dir / "private-text.jpg"
        path.write_bytes(b"jpeg")
        return {ts: path for ts in timestamps}


@pytest.fixture
def service(tmp_path, monkeypatch):
    for name in _ENV_OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    config = load_config(overrides={
        "general": {"data_dir": str(tmp_path), "timezone": "UTC"},
        "llm": {"api_key": "private-text", "vision_model": "private-vision", "item_model": "private-item"},
        "vision": {"enabled": True, "max_frames": 2, "frames_per_request": 1},
        "digest": {"merge_repeats": False},
        "bilibili": {"max_concurrency": 1},
    })
    store = Store(config.db_path)
    logs = []
    svc = DigestService(config, store=store, bili=SimpleNamespace(stop_requested=False),
                        frame_fetcher=Frames(), progress=logs.append)
    for i in (1, 2):
        bvid = f"BV1demo000{i}"
        store.upsert_events([WatchEvent(
            bvid=bvid, aid=i, title=f"private-title-{i}", up_name="private-up", up_mid=1,
            cover_url=PRIVATE, duration=600, video_time=200, view_at=i, local_date=DAY, progress=200,
        )])
        store.save_video_meta(bvid, {"bvid": bvid, "title": f"private-title-{i}", "duration": 600})
        store.save_transcript(bvid, source="private-source", language="zh", text="字" * 100,
                              segments=[], coverage=0.3, notes=PRIVATE)
    try:
        yield svc, logs
    finally:
        store.close()


def response(content, tokens=11):
    return httpx.Response(200, json={
        "choices": [{"message": {"content": json.dumps(content)}}],
        "usage": {"prompt_tokens": tokens, "completion_tokens": 7},
    })


async def process(service, handler):
    svc, logs = service
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        svc._llm = LLMClient(svc.config.llm, client=http)
        summary = await svc.process_day(DAY)
    assert not current_item.get() and current_progress.get() is None
    assert not logs[0].item and not logs[-1].item
    for e in logs:
        assert isinstance(e, str) and isinstance(e, ProgressEvent)
        assert e.level in {"INFO", "WARN", "ERROR"} and e.stage
        assert 'private-' not in e.safe
        assert all(word not in e.safe + str(e) for word in ("private-text", "private-up", "private-source", "BV1demo", "secret.example", "https://"))
        if 'private-title' in e:
            assert e.stage == '单条' and e.safe == '开始处理视频'
    return summary


@pytest.mark.asyncio
async def test_service_degrades_vision_failure_to_transcript_only(service):
    svc, logs = service
    calls = []

    def handler(request):
        if json.loads(request.content)["model"] == "private-vision":
            calls.append(request)
            return httpx.Response(403, text=PRIVATE)
        return response({"one_liner": "ok", "summary": "ok"})

    summary = await process(service, handler)
    assert (summary.watched, summary.processed, summary.degraded, summary.failed) == (2, 2, 0, [])
    assert svc.frame_fetcher.calls == ["BV1demo0001"] and len(calls) == 2
    assert sum("后续视频跳过画面采样" in e for e in logs) == 1
    assert any("调用全部失败" in e and e.level == "ERROR" and e.item == "1/2" for e in logs)
    assert any("HTTP 403" in e.safe and e.stage == "视觉" for e in logs)
    assert any(e.stage == "总结" and e.item == "2/2" for e in logs)


@pytest.mark.asyncio
async def test_partial_batches_keep_notes_and_do_not_suspend(service):
    svc, logs = service
    calls = 0

    def handler(request):
        nonlocal calls
        if json.loads(request.content)["model"] == "private-vision":
            calls += 1
            if calls % 2:
                raise ValueError(PRIVATE)
            return response({"segments": [{"visual": PRIVATE}]}, 37)
        return response({"summary": "ok"})

    summary = await process(service, handler)
    assert not summary.failed and len(svc.frame_fetcher.calls) == 2 and calls == 4
    assert [e.item for e in logs if "部分失败" in e and e.level == "WARN"] == ["1/2", "2/2"]
    assert sum("第 2/2 批" in e and "输入 37 / 输出 7" in e and "耗时" in e for e in logs) == 2
    assert sum("获得 2/2 帧" in e for e in logs) == 2
    assert sum("保留 1 条描述" in e for e in logs) == 2


@pytest.mark.asyncio
async def test_concurrent_retries_use_queue_position_even_for_repeated_video(service, monkeypatch):
    svc, logs = service
    events = svc.store.events_for_date(DAY)
    monkeypatch.setattr(svc.store, "events_for_date", lambda date: [events[0], events[0]])
    svc._concurrency = 2
    svc._item_sem = asyncio.Semaphore(2)
    both_started = asyncio.Event()
    seen = set()

    async def handler(request):
        if json.loads(request.content)["model"] != "private-vision":
            return response({"summary": "ok"})
        task = asyncio.current_task()
        if task not in seen:
            seen.add(task)
            if len(seen) == 2:
                both_started.set()
            await asyncio.wait_for(both_started.wait(), 2)
            return httpx.Response(429, headers={"Retry-After": "0"}, text=PRIVATE)
        return response({"segments": [{"visual": PRIVATE}]})

    summary = await process(service, handler)
    assert summary.processed == 2 and not summary.failed
    retries = [e for e in logs if "HTTP 429" in e]
    assert sorted(e.item for e in retries) == ["1/2", "2/2"]
    assert all(e.stage == "视觉" and e.level == "WARN" for e in retries)
    assert all(e.item in {"1/2", "2/2"} for e in logs[1:-1])


@pytest.mark.asyncio
async def test_fetch_risk_stops_without_model_calls(service, monkeypatch):
    svc, logs = service

    async def risk(*args):
        raise RiskControlError(PRIVATE)

    monkeypatch.setattr(svc.frame_fetcher, "fetch", risk)
    summary = await process(service, lambda request: pytest.fail("不应调用模型"))
    assert summary.stopped_by_risk and not summary.processed
    assert [e.item for e in logs if e.stage == "风控" and e.level == "ERROR"] == ["1/2"]


@pytest.mark.asyncio
async def test_empty_output_is_not_call_failure_and_partial_summary_counted(service):
    svc, logs = service

    def handler(request):
        if json.loads(request.content)["model"] == "private-vision":
            return response({"segments": [{}, None]})
        return httpx.Response(401, text=PRIVATE)

    summary = await process(service, handler)
    assert summary.processed == summary.degraded == 2 and summary.circuit_broken
    assert len(svc.frame_fetcher.calls) == 2
    assert sum("未获得有效描述" in e for e in logs) == 2
    assert not any("调用全部失败" in e for e in logs)
