"""审查 P1-5 / P1-6 / P1-7 与 P2「配置项未生效」的回归测试。

覆盖点：
* bilibili：``fetch_subtitle_tracks`` 不再吞掉 ``RiskControlError``；
  ``-101`` / ``-400`` 不在 ``RISK_CODES`` 中，走快速失败、不重试；
  字幕备注改为返回值传递，并发 worker 不互相覆盖；``_get_mixin_key`` 有锁。
* store：``recent_digest_tags`` 按日聚合多视频标签；``IN (?,…)`` 按 500 分块；
  结构变更后 ``SCHEMA_VERSION`` 递增。
* llm：``Retry-After`` 支持 HTTP-Date；400 + ``response_format`` 自动降级重试一次；
  单日 token 预算闸门。
* summarize：单视频 token 用量累加 ``LLMResponse.usage``，不受并发影响。
* service / config：并发数取配置 ``max_concurrency``；不再覆盖用户设置的 ``max_frames``。
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from gaze.config import load_config
from gaze.fetch.bilibili import (
    RISK_CODES,
    BilibiliClient,
    BilibiliError,
    RiskControlError,
)
from gaze.llm.client import LLMClient, LLMError, LLMResponse, Usage, parse_retry_after
from gaze.store import SCHEMA_VERSION, Store, WatchEvent
from gaze.summarize.video import VideoSummarizer
from gaze.transcript.pipeline import Transcript


# ------------------------------------------------------------ helpers
def _bili_settings(**extra: Any):
    cfg = load_config(overrides={
        "bilibili": {
            "sessdata": "sess",
            "request_interval": 0.0,
            "request_jitter": 0.0,
            "max_retries": 3,
            **extra,
        },
    })
    return cfg.bilibili


def _llm_settings(**extra: Any):
    cfg = load_config(overrides={"llm": {"api_key": "sk-test", **extra}})
    return cfg.llm


class FakeBiliHttp:
    """假的 httpx.AsyncClient：按 URL 返回预设响应，并记录每次请求。"""

    def __init__(self, responses: dict[str, list[Any]]):
        self.responses = {k: list(v) for k, v in responses.items()}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def get(self, url: str, params: dict[str, Any] | None = None, **kw: Any):
        self.calls.append((url, dict(params or {})))
        queue = self.responses.get(url)
        if not queue:
            raise httpx.HTTPError(f"unexpected url {url}")
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    def count(self, url: str) -> int:
        return sum(1 for u, _ in self.calls if u == url)


def _json_response(payload: dict[str, Any], status: int = 200, headers=None):
    return httpx.Response(
        status, json=payload, headers=headers or {},
        request=httpx.Request("GET", "https://api.bilibili.com/x"),
    )


def _text_response(text: str, status: int = 200, headers=None):
    return httpx.Response(
        status, text=text, headers=headers or {},
        request=httpx.Request("POST", "https://llm.test/chat/completions"),
    )


def _player_payload(tracks: list[dict[str, Any]]) -> dict[str, Any]:
    return {"code": 0, "data": {"subtitle": {"subtitles": tracks}}}


# ------------------------------------------------------------ bilibili：风控不再被吞掉
@pytest.mark.asyncio
async def test_fetch_subtitle_tracks_propagates_risk_control_error():
    from gaze.fetch.bilibili import API_PLAYER_WBI_V2

    http = FakeBiliHttp({
        "https://api.bilibili.com/x/web-interface/nav": [_json_response({
            "code": 0,
            "data": {"wbi_img": {
                "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
            }},
        })],
        API_PLAYER_WBI_V2: [_json_response({"code": -352, "message": "风控校验失败"})],
    })
    client = BilibiliClient(_bili_settings(risk_policy="stop"), client=http)
    with pytest.raises(RiskControlError):
        await client.fetch_subtitle_tracks("BV1", aid=1, cid=2)
    # 风控是致命错误：不应再对 player/v2 做兜底请求
    assert http.count(API_PLAYER_WBI_V2) == 1


@pytest.mark.asyncio
async def test_fetch_subtitles_with_note_propagates_risk_control_error():
    from gaze.fetch.bilibili import API_PLAYER_WBI_V2

    http = FakeBiliHttp({
        "https://api.bilibili.com/x/web-interface/nav": [_json_response({
            "code": 0,
            "data": {"wbi_img": {
                "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
            }},
        })],
        API_PLAYER_WBI_V2: [_json_response({"code": -403, "message": "访问权限不足"})],
    })
    client = BilibiliClient(_bili_settings(risk_policy="stop"), client=http)
    with pytest.raises(RiskControlError):
        await client.fetch_subtitles_with_note("BV1", aid=1, cid=2, title="标题")
    assert client.stop_requested is True


# ------------------------------------------------------------ bilibili：-101 / -400 快速失败
def test_risk_codes_exclude_login_and_bad_request_codes():
    assert -101 not in RISK_CODES
    assert -400 not in RISK_CODES
    # 真正的风控码仍在
    assert -352 in RISK_CODES
    assert -412 in RISK_CODES


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [-101, -400])
async def test_unsafe_codes_fail_fast_without_retry(code):
    from gaze.fetch.bilibili import API_VIEW

    http = FakeBiliHttp({
        API_VIEW: [_json_response({"code": code, "message": "未登录 / 请求错误"})],
    })
    client = BilibiliClient(_bili_settings(max_retries=4), client=http)
    with pytest.raises(BilibiliError) as info:
        await client.fetch_video_meta("BV1")
    assert not isinstance(info.value, RiskControlError)
    assert info.value.code == code
    # 只请求一次，不重试
    assert http.count(API_VIEW) == 1


# ------------------------------------------------------------ bilibili：并发下备注不串
class _NoteClient(BilibiliClient):
    """按 bvid 决定字幕质量：容易被判为错轨的关键词标题。"""

    async def fetch_subtitle_tracks(self, bvid, *, aid=None, cid=None):
        from gaze.fetch.bilibili import SubtitleTrack

        return [SubtitleTrack(lan="ai-zh", url=f"https://sub.test/{bvid}")]

    async def _download_subtitle(self, url, *, verify_stable=False):
        await asyncio.sleep(0)
        return [{"start": 0, "end": 5,
                 "text": "这是一段与标题完全无关的手机评测字幕内容啊哈"}]


@pytest.mark.asyncio
async def test_concurrent_subtitle_notes_do_not_cross():
    client = _NoteClient(_bili_settings())
    titles = {"BVaaa": "日本井盖设计观察记录", "BVbbb": "前端的工程化实践总结"}
    results = await asyncio.gather(*(
        client.fetch_subtitles_with_note(bvid, aid=1, cid=2, title=title)
        for bvid, title in titles.items()
    ))
    for (result, note), bvid in zip(results, titles):
        assert result is None
        assert note.startswith("字幕被丢弃：")
        assert "ai-zh" in note
    # 每次调用拿到的备注都是自己的，互不覆盖


@pytest.mark.asyncio
async def test_last_subtitle_note_stays_readable_for_compat():
    client = _NoteClient(_bili_settings())
    assert client.last_subtitle_note == ""
    await client.fetch_subtitles("BVaaa", aid=1, cid=2, title="日本井盖设计观察记录")
    # 兼容旧接口：只读属性仍能读到最近一次备注
    assert client.last_subtitle_note.startswith("字幕被丢弃：")


# ------------------------------------------------------------ bilibili：WBI 密钥只取一次
@pytest.mark.asyncio
async def test_mixin_key_is_fetched_once_under_concurrency():
    from gaze.fetch.bilibili import API_NAV

    http = FakeBiliHttp({
        API_NAV: [_json_response({
            "code": 0,
            "data": {"wbi_img": {
                "img_url": "https://i0.hdslb.com/bfs/wbi/7cd084941338484aae1ad9425b84077c.png",
                "sub_url": "https://i0.hdslb.com/bfs/wbi/4932caff0ff746eab6f01bf08b70ac45.png",
            }},
        })],
    })
    client = BilibiliClient(_bili_settings(), client=http)
    keys = await asyncio.gather(*(client._get_mixin_key() for _ in range(8)))
    assert len(set(keys)) == 1
    assert http.count(API_NAV) == 1


# ------------------------------------------------------------ store：聚合 / 分块 / 版本
def _event(bvid: str, day: str, video_time: int = 100) -> WatchEvent:
    view_at = int(datetime.fromisoformat(day).replace(tzinfo=timezone.utc).timestamp())
    return WatchEvent(bvid, 1, f"标题{bvid}", "UP", 1, "", 600, video_time,
                      view_at, day)


def test_recent_digest_tags_aggregates_every_video_of_a_day(tmp_path: Path):
    with Store(tmp_path / "db.sqlite3") as store:
        store.upsert_events([
            _event("BV1", "2026-12-01", 100),
            _event("BV2", "2026-12-01", 200),
            _event("BV3", "2026-12-02", 300),
        ])
        store.save_video_digest("BV1", {"status": "done", "tags": ["前端", "React"]})
        store.save_video_digest("BV2", {"status": "done", "tags": ["Rust", "前端"]})
        store.save_video_digest("BV3", {"status": "done", "tags": ["财经"]})

        rows = store.recent_digest_tags(14, "2026-12-03")

    by_date = {r["date"]: r for r in rows}
    assert [r["date"] for r in rows] == ["2026-12-02", "2026-12-01"]
    assert by_date["2026-12-01"]["videos"] == 2
    assert by_date["2026-12-01"]["seconds"] == 300
    # 两天的标签都在，且同一天内去重、保序
    assert by_date["2026-12-01"]["tags"] == ["前端", "React", "Rust"]
    assert by_date["2026-12-02"]["tags"] == ["财经"]


def test_recent_digest_tags_respects_days_window(tmp_path: Path):
    with Store(tmp_path / "db.sqlite3") as store:
        event = _sub_event("BVold", "2026-11-01")
        store.upsert_events([event, _event("BVnew", "2026-12-01")])
        store.save_video_digest("BVold", {"status": "done", "tags": ["旧"]})
        store.save_video_digest("BVnew", {"status": "done", "tags": ["新"]})
        rows = store.recent_digest_tags(1, "2026-12-02")
    assert [r["date"] for r in rows] == ["2026-12-01"]


def _sub_event(bvid: str, day: str) -> WatchEvent:
    return _event(bvid, day)


def test_in_queries_are_chunked_beyond_sqlite_variable_limit(tmp_path: Path):
    bvids = [f"BV{i:04d}" for i in range(1200)]
    with Store(tmp_path / "db.sqlite3") as store:
        store.upsert_events([_event(b, "2026-12-01", 10) for b in bvids])
        for b in bvids:
            store.save_video_digest(b, {"status": "done", "tags": [f"t{b}"]})
            store.save_video_tags(b, {"domain": "tech", "topics": [b]})

        digests = store.digests_for_bvids(bvids)
        tags = store.tags_for_bvids(bvids)
        rows = store.tag_rows_for_dates(["2026-12-01"])

    assert len(digests) == len(bvids)
    assert len(tags) == len(bvids)
    assert len(rows) == len(bvids)


def test_schema_version_matches_columns_added_by_ensure_columns(tmp_path: Path):
    # _ensure_columns 给老库补了 chapters_json，这属于结构变更，版本必须递增
    assert SCHEMA_VERSION >= 2
    with Store(tmp_path / "db.sqlite3") as store:
        version = store._conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()[0]
    assert version == str(SCHEMA_VERSION)


# ------------------------------------------------------------ llm：Retry-After
def test_parse_retry_after_accepts_seconds_and_http_date():
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after(" 0.5 ") == 0.5
    target = datetime.now(timezone.utc) + timedelta(seconds=30)
    parsed = parse_retry_after(format_datetime(target, usegmt=True))
    assert parsed is not None and 25 <= parsed <= 31
    # 已过期的 HTTP-Date 视为 0，立即重试
    past = datetime.now(timezone.utc) - timedelta(seconds=30)
    assert parse_retry_after(format_datetime(past, usegmt=True)) == 0.0
    # 解析不了 → None，交给默认退避
    assert parse_retry_after("not-a-date") is None
    assert parse_retry_after("") is None
    assert parse_retry_after(None) is None


class _RecordingClient:
    def __init__(self, responses: list[Any]):
        self.responses = list(responses)
        self.payloads: list[dict[str, Any]] = []

    async def post(self, url: str, json: dict[str, Any] | None = None, **kw: Any):
        self.payloads.append(dict(json or {}))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.mark.asyncio
async def test_429_http_date_retry_after_is_honored(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr("gaze.llm.client.asyncio.sleep", fake_sleep)
    retry_at = datetime.now(timezone.utc) + timedelta(seconds=20)
    transport = _RecordingClient([
        _text_response("busy", 429, {"retry-after": format_datetime(retry_at, usegmt=True)}),
        httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        }, request=httpx.Request("POST", "https://llm.test/chat/completions")),
    ])
    client = LLMClient(_llm_settings(), client=transport)
    resp = await client.chat([{"role": "user", "content": "hi"}])
    assert resp.text == "ok"
    assert len(sleeps) == 1
    assert 15 <= sleeps[0] <= 21       # 按 HTTP-Date 算出的等待，而不是默认指数退避


# ------------------------------------------------------------ llm：400 降级
@pytest.mark.asyncio
async def test_400_with_json_mode_downgrades_and_retries_once():
    transport = _RecordingClient([
        _text_response("response_format is not supported", 400),
        httpx.Response(200, json={
            "choices": [{"message": {"content": '{"ok": true}'}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4},
        }, request=httpx.Request("POST", "https://llm.test/chat/completions")),
    ])
    client = LLMClient(_llm_settings(), client=transport)
    resp = await client.chat(
        [{"role": "user", "content": "hi"}], json_mode=True, retries=4,
    )
    assert resp.text == '{"ok": true}'
    assert len(transport.payloads) == 2
    assert transport.payloads[0].get("response_format") == {"type": "json_object"}
    assert "response_format" not in transport.payloads[1]


@pytest.mark.asyncio
async def test_400_without_json_mode_still_raises():
    transport = _RecordingClient([_text_response("bad request", 400)])
    client = LLMClient(_llm_settings(), client=transport)
    with pytest.raises(LLMError):
        await client.chat([{"role": "user", "content": "hi"}])
    assert len(transport.payloads) == 1


@pytest.mark.asyncio
async def test_downgrade_happens_only_once():
    transport = _RecordingClient([
        _text_response("bad", 400),
        _text_response("bad", 400),
    ])
    client = LLMClient(_llm_settings(), client=transport)
    with pytest.raises(LLMError):
        await client.chat([{"role": "user", "content": "hi"}], json_mode=True)
    assert len(transport.payloads) == 2      # 降级一次后不再无限重试


# ------------------------------------------------------------ llm：token 预算
@pytest.mark.asyncio
async def test_daily_token_budget_blocks_further_requests():
    ok = httpx.Response(200, json={
        "choices": [{"message": {"content": "ok"}}],
        "usage": {"prompt_tokens": 60, "completion_tokens": 40},
    }, request=httpx.Request("POST", "https://llm.test/chat/completions"))
    transport = _RecordingClient([ok])
    client = LLMClient(_llm_settings(max_daily_tokens=100), client=transport)
    await client.chat([{"role": "user", "content": "hi"}])
    assert client.usage.total == 100
    with pytest.raises(LLMError) as info:
        await client.chat([{"role": "user", "content": "again"}])
    assert "预算" in str(info.value)
    assert len(transport.payloads) == 1      # 超限后没有再发请求


@pytest.mark.asyncio
async def test_daily_token_budget_zero_means_unlimited():
    ok = httpx.Response(200, json={
        "choices": [{"message": {"content": "ok"}}],
        "usage": {"prompt_tokens": 10_000, "completion_tokens": 10_000},
    }, request=httpx.Request("POST", "https://llm.test/chat/completions"))
    transport = _RecordingClient([ok, ok, ok])
    client = LLMClient(_llm_settings(max_daily_tokens=0), client=transport)
    for _ in range(3):
        await client.chat([{"role": "user", "content": "hi"}])
    assert client.usage.total == 60_000


# ------------------------------------------------------------ summarize：单视频用量累加
class _ScriptedLLM:
    def __init__(self, usage: Usage):
        self.usage = Usage()
        self._per_call = usage
        self.settings = type("S", (), {"vision_model": "", "item_model": "fake"})()

    async def chat_json(self, messages, **kwargs):
        data = {
            "one_liner": "一句话", "summary": "摘要", "key_points": ["p"],
            "tags": ["t"], "category": "技术", "quality_score": 5.0,
            "sentiment": "中性", "action_items": [], "evidence_quality": "strong",
            "claims_to_verify": [],
            # 分段提炼会把返回当成 dict 用；这里多给一份兼容字段
            "points": ["分段要点"], "topics": ["主题"], "quotable": "",
        }
        return data, LLMResponse(text="{}", usage=Usage(
            prompt_tokens=self._per_call.prompt_tokens,
            completion_tokens=self._per_call.completion_tokens,
        ))

    async def chat(self, *a, **kw):
        raise NotImplementedError


@pytest.mark.asyncio
async def test_video_token_usage_sums_own_responses_not_global_delta():
    cfg = load_config(overrides={"llm": {"api_key": "k"}})
    llm = _ScriptedLLM(Usage(prompt_tokens=100, completion_tokens=50))
    summarizer = VideoSummarizer(llm, cfg.llm)

    # 模拟「另一个并发 worker 已经用了 9999 token」，全局差值法会把它算进来
    llm.usage.add(Usage(prompt_tokens=9999, completion_tokens=0))

    transcript = Transcript(
        bvid="BV1", source="ai",
        text="这是一段足够长的字幕内容。" * 400,
        segments=[{"start": 0, "end": 30, "text": "片段"}], coverage=0.9,
    )
    result = await summarizer.summarize(
        meta={"title": "标题", "duration": 600, "tags": ["t"]},
        transcript=transcript,
    )
    usage = result.token_usage
    assert usage["prompt_tokens"] > 0
    assert usage["total_tokens"] == usage["prompt_tokens"] + usage["completion_tokens"]
    # 远小于 9999，说明没有把别人的用量算进来
    assert usage["total_tokens"] < 5000


@pytest.mark.asyncio
async def test_video_token_usage_accumulates_every_llm_response():
    cfg = load_config(overrides={"llm": {
        "api_key": "k", "chunk_chars": 800, "chunk_overlap": 0,
    }})
    llm = _ScriptedLLM(Usage(prompt_tokens=100, completion_tokens=50))
    summarizer = VideoSummarizer(llm, cfg.llm)

    # 10 个句子，每句 401 字；chunk_chars=800、无重叠 → 每块正好一句，
    # 走分段提炼（10 次调用）+ 1 次最终汇总 = 11 次，每次 usage 150。
    sentence = "内容" * 200 + "。"
    transcript = Transcript(
        bvid="BV1", source="ai", text=sentence * 10,
        segments=[{"start": 0, "end": 30, "text": "片段"}], coverage=0.9,
    )
    result = await summarizer.summarize(
        meta={"title": "标题", "duration": 600, "tags": ["t"]},
        transcript=transcript,
    )
    assert result.token_usage["prompt_tokens"] == 11 * 100
    assert result.token_usage["completion_tokens"] == 11 * 50
    assert result.token_usage["total_tokens"] == 11 * 150


# ------------------------------------------------------------ service / config：配置项生效
def test_service_concurrency_uses_configured_max_concurrency(tmp_path: Path):
    from gaze.service import DigestService

    cfg = load_config(overrides={
        "general": {"data_dir": str(tmp_path)},
        "bilibili": {"max_concurrency": 5},
        "llm": {"api_key": "k"},
    })
    service = DigestService(cfg, store=Store(cfg.db_path), bili=object(), llm=object())
    try:
        assert service._concurrency == 5
        assert service._item_sem._value == 5
    finally:
        service.store.close()


@pytest.mark.asyncio
async def test_process_day_starts_max_concurrency_workers(tmp_path: Path):
    from gaze.service import DigestService

    cfg = load_config(overrides={
        "general": {"data_dir": str(tmp_path)},
        "bilibili": {"max_concurrency": 3},
        "llm": {"api_key": "k"},
        "vision": {"enabled": False},
        "transcript": {"prefer": []},
    })
    cfg.ensure_dirs()
    store = Store(cfg.db_path)
    store.upsert_events([_event(f"BV{i:04d}", "2026-12-06", 60) for i in range(6)])

    class _NoTranscript(Exception):
        pass

    class _FailingBili:
        stop_requested = False

        async def fetch_video_meta(self, bvid):
            raise BilibiliError("offline")

    class _Bili(_FailingBili):
        pass

    service = DigestService(cfg, store=store, bili=_Bili(), llm=_ScriptedLLM(Usage()))
    started = asyncio.Event()
    gate = asyncio.Event()
    active = {"now": 0, "peak": 0}

    async def fake_process(bili, llm, ev, *, force=False):
        active["now"] += 1
        active["peak"] = max(active["peak"], active["now"])
        if active["now"] >= 3:
            started.set()
        await gate.wait()
        active["now"] -= 1
        return type("R", (), {"to_store": lambda self: {"visual": {}}})()

    service._process_one = fake_process  # type: ignore[assignment]
    task = asyncio.create_task(service.process_day("2026-12-06"))
    await asyncio.wait_for(started.wait(), timeout=5)
    gate.set()
    await task
    store.close()
    assert active["peak"] == 3


def test_vision_max_frames_is_not_overridden_without_min_interval(tmp_path: Path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text(
        "[vision]\nenabled = true\nmax_frames = 6\n",
        encoding="utf-8",
    )
    cfg = load_config(cfg_file)
    assert cfg.vision.max_frames == 6
    assert cfg.vision.min_interval_sec == 15


def test_vision_default_max_frames_when_absent(tmp_path: Path):
    cfg_file = tmp_path / "config.toml"
    cfg_file.write_text("[vision]\nenabled = true\n", encoding="utf-8")
    cfg = load_config(cfg_file)
    assert cfg.vision.max_frames == 80


def test_llm_max_daily_tokens_config_default_and_override():
    assert load_config().llm.max_daily_tokens == 0
    cfg = load_config(overrides={"llm": {"max_daily_tokens": 123456}})
    assert cfg.llm.max_daily_tokens == 123456
