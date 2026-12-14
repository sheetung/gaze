"""上游连续失败时的熔断：快速失败、不把整天的任务耗在重试上。

模拟上游持续 502（截图里那种情况），确认：
1. 连续失败到阈值后立刻进入冷却，后续调用不再发请求、不再等待；
2. 冷却期内的错误信息能指导用户（明确是上游服务不可用）；
3. 恢复成功后计数清零，当天还能继续跑。
"""

import asyncio

import httpx
import pytest

from gaze.config import load_config
from gaze.llm.client import BREAKER_THRESHOLD, LLMClient, LLMError


@pytest.fixture
def conf(tmp_path, monkeypatch):
    from gaze.config import _ENV_OVERRIDES

    for name in _ENV_OVERRIDES:
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "config.toml"
    path.write_text(
        '[general]\ntimezone = "UTC"\n[llm]\nbase_url = "https://upstream.example/v1"\n'
        'api_key = "synthetic-key"\nmax_retries = 4\n',
        encoding="utf-8",
    )
    return load_config(path)


def build_client(conf, handler, monkeypatch):
    """构造带 MockTransport 的客户端，并把重试等待打成 0 以免测试变慢。

    用 pytest 的 monkeypatch（测试结束自动还原），不要手工造 MonkeyPatch：
    否则 ``asyncio.sleep`` 会被全局替换，影响后面所有测试的时序。
    """
    transport_client = httpx.AsyncClient(transport=httpx.MockTransport(handler), timeout=5)
    client = LLMClient(conf.llm, client=transport_client)
    sleeps = []

    async def fast_sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr("gaze.llm.client.asyncio.sleep", fast_sleep)
    return client, sleeps, transport_client


def chat(client):
    return asyncio.run(client.chat([{"role": "user", "content": "hi"}]))


def test_breaker_opens_after_repeated_502_and_fails_fast(conf, monkeypatch):
    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(502, text="bad gateway")

    client, sleeps, _ = build_client(conf, handler, monkeypatch)
    errors = []
    for _ in range(BREAKER_THRESHOLD + 2):
        try:
            chat(client)
        except LLMError as exc:
            errors.append(str(exc))
    assert calls, "应至少尝试过请求"
    assert client.upstream_blocked is True
    assert any("上游模型服务暂时不可用" in message for message in errors)
    # 熔断后不再新增请求
    before = len(calls)
    with pytest.raises(LLMError):
        chat(client)
    assert len(calls) == before, "熔断期不应再发请求"
    # 也不该继续 sleep 等待
    assert len(sleeps) <= BREAKER_THRESHOLD * 2


def test_breaker_message_is_actionable(conf, monkeypatch):
    def handler(request):
        return httpx.Response(502, text="bad gateway")

    client, _, _ = build_client(conf, handler, monkeypatch)
    for _ in range(BREAKER_THRESHOLD):
        try:
            chat(client)
        except LLMError:
            pass
    assert client.upstream_blocked
    assert "502" in client.upstream_reason
    try:
        chat(client)
    except LLMError as exc:
        assert "上游模型服务暂时不可用" in str(exc)


def test_recovery_resets_the_streak(conf, monkeypatch):
    state = {"fail": True}

    def handler(request):
        if state["fail"]:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, json={
            "choices": [{"message": {"content": "ok"}}],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1},
        })

    client, _, _ = build_client(conf, handler, monkeypatch)
    for _ in range(2):
        try:
            chat(client)
        except LLMError:
            pass
    assert client._fail_streak >= 1
    client._breaker_until = 0.0  # 模拟冷却结束，允许一次探测
    state["fail"] = False
    response = chat(client)
    assert response.text == "ok"
    assert client._fail_streak == 0
    assert client.upstream_blocked is False


def test_cooldown_expires(conf, monkeypatch):
    def handler(request):
        return httpx.Response(502, text="bad gateway")

    client, _, _ = build_client(conf, handler, monkeypatch)
    for _ in range(BREAKER_THRESHOLD):
        try:
            chat(client)
        except LLMError:
            pass
    assert client.upstream_blocked is True
    monkeypatch.setattr(client, "_breaker_until", 0.0)  # 模拟冷却结束
    assert client.upstream_blocked is False


def test_breaker_errors_are_treated_as_fatal_in_service():
    from gaze.service import _is_fatal_llm_error

    assert _is_fatal_llm_error("上游模型服务暂时不可用（连续失败已暂停调用）") is True
    assert _is_fatal_llm_error("普通网络抖动") is False


def test_breaker_events_do_not_expose_errors(conf):
    from gaze.progress import ProgressEvent

    logs = []
    client = LLMClient(conf.llm, on_event=logs.append)
    for _ in range(BREAKER_THRESHOLD + 1):
        client._note_upstream_failure("private-text")
    client._note_upstream_ok()
    assert [e.level for e in logs] == ["ERROR", "INFO"]
    assert all(isinstance(e, ProgressEvent) and e.stage == "模型" and not e.item for e in logs)
    assert all("private-text" not in e + e.safe for e in logs)
