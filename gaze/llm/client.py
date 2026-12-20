"""OpenAI 兼容的 LLM 客户端。

支持 DeepSeek / 硅基流动 / 通义 / 本地 Ollama 等所有 ``/chat/completions`` 兼容端点。
特性：

* 指数退避 + 抖动重试（429 / 5xx / 网络错误），4xx 不重试；
* **进程内并发闸门**：控制同时在飞的请求数，避免把上游打满或账单一夜翻倍；
* **Token 预算统计**：每轮任务汇总用量，方便核对成本；
* 结构化输出：要求模型返回 JSON，并用宽容解析（去 ```json 围栏、截取首个
  JSON 对象）兜底——不同服务商对 ``response_format`` 的支持并不一致。
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import re
import time
from dataclasses import dataclass, field
from datetime import timezone
from email.utils import parsedate_to_datetime
from typing import Any, Callable

import httpx

from ..config import LLMSettings
from ..progress import ProgressEvent, current_progress, current_stage, safe_error


class LLMError(RuntimeError):
    usage: Usage | None = None

    def __init__(self, message: str, *, safe: str | None = None):
        super().__init__(message)
        # safe_message 只放固定文案或状态码；原始 message 可能含上游响应正文。
        self.safe_message = safe


MAX_RETRY_AFTER_SEC = 60.0
# 上游连续失败到这个次数就熔断：宁可当天只出统计版，也不要把 19 条视频
# 各重试 4 次、每条等十几秒地磨下去。
BREAKER_THRESHOLD = 4
BREAKER_COOLDOWN_SEC = 180.0


def parse_retry_after(value: str | None) -> float | None:
    """解析 ``Retry-After``：既支持秒数，也支持 HTTP-Date（上限 60 秒）。

    返回等待秒数；无法解析或非有限数字时返回 ``None``，交由调用方回退到默认退避。
    HTTP-Date 已过期时按 0 处理（立即重试）。
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    # 数字秒数
    try:
        seconds = float(text)
    except ValueError:
        seconds = None
    if seconds is not None:
        if not math.isfinite(seconds):
            return None
        return min(MAX_RETRY_AFTER_SEC, max(0.0, seconds))
    # HTTP-Date，例如 "Wed, 21 Oct 2015 07:28:00 GMT"
    try:
        dt = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = dt.timestamp() - time.time()
    if not math.isfinite(delta):
        return None
    return min(MAX_RETRY_AFTER_SEC, max(0.0, delta))


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0

    def add(self, other: "Usage") -> None:
        self.prompt_tokens += other.prompt_tokens
        self.completion_tokens += other.completion_tokens

    @property
    def total(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def as_dict(self) -> dict[str, int]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total,
        }


@dataclass
class LLMResponse:
    text: str
    usage: Usage = field(default_factory=Usage)
    raw: dict[str, Any] | None = None


def extract_json(text: str) -> Any:
    """从模型输出里尽量抠出一个 JSON 对象/数组。"""
    if not text:
        raise LLMError("模型返回为空", safe="模型返回为空")
    stripped = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", stripped, re.S)
    if fence:
        stripped = fence.group(1).strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    # 容忍前后说明，但不能把截断对象中的 tags 等数组当成完整响应。
    start = re.search(r'[\[{]', stripped)
    if start:
        try:
            return json.JSONDecoder().raw_decode(stripped, start.start())[0]
        except json.JSONDecodeError:
            pass
    raise LLMError("无法解析模型返回的 JSON", safe="模型返回内容无法解析")


def _json_object(response: LLMResponse, limit: int, required_text: str | None = None) -> dict[str, Any]:
    try:
        data = extract_json(response.text)
        if isinstance(data, dict) and data:
            if not required_text or (isinstance(data.get(required_text), str) and data[required_text].strip()):
                return data
            reason = 'JSON 缺少必要正文'
        else:
            reason = '未返回有效 JSON 对象'
    except LLMError:
        reason = 'JSON 格式错误' if response.text.strip() else '模型正文为空'
    choice = ((response.raw or {}).get('choices') or [{}])[0]
    if choice.get('finish_reason') in ('length', 'max_tokens'):
        reason = f'模型输出被截断（请求上限 {limit} tokens）'
    elif limit > 0 and response.usage.completion_tokens == limit:
        reason = f'模型输出疑似截断（达到 {limit} tokens）'
    error = LLMError(reason)
    error.usage = response.usage
    raise error


class LLMClient:
    def __init__(
        self,
        settings: LLMSettings,
        *,
        max_concurrency: int = 3,
        client: httpx.AsyncClient | None = None,
        on_event: Callable[[str], None] | None = None,
        on_usage: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.settings = settings
        self.usage = Usage()
        # 熔断状态：连续上游失败计数 + 冷却截止时间
        self._fail_streak = 0
        self._breaker_until = 0.0
        self._breaker_reason = ""
        self._breaker_announced = False
        self._sem = asyncio.Semaphore(max(1, max_concurrency))
        self._client = client
        self._own_client = client is None
        self._on_event = on_event
        self._on_usage = on_usage

    def _emit_event(self, message: str, level: str = "WARN") -> None:
        callback = self._on_event or current_progress.get()
        if callback is not None:
            try:
                callback(ProgressEvent(message, safe=message, stage=current_stage.get(), level=level))
            except Exception:
                pass

    def _emit_usage(self, payload: dict[str, Any]) -> None:
        if self._on_usage is not None:
            try:
                self._on_usage(payload)
            except Exception:
                pass

    async def __aenter__(self) -> "LLMClient":
        if self._client is None:
            self._client = httpx.AsyncClient(
                timeout=self.settings.request_timeout,
                headers={
                    "Authorization": f"Bearer {self.settings.api_key}",
                    "Content-Type": "application/json",
                },
            )
        return self

    async def __aexit__(self, *exc: object) -> None:
        if self._own_client and self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            raise RuntimeError("LLMClient 未初始化，请使用 async with")
        return self._client

    # ---------------- 上游熔断 ----------
    @property
    def upstream_blocked(self) -> bool:
        """上游是否处于熔断冷却期（调用会立刻失败，不产生等待）。"""
        return time.monotonic() < self._breaker_until

    @property
    def upstream_reason(self) -> str:
        return self._breaker_reason

    def _note_upstream_ok(self) -> None:
        if self._fail_streak or self._breaker_announced:
            self._emit_event("上游模型服务已恢复", "INFO")
        self._fail_streak = 0
        self._breaker_until = 0.0
        self._breaker_reason = ""
        self._breaker_announced = False

    def _note_upstream_failure(self, reason: str) -> None:
        self._fail_streak += 1
        if self._fail_streak >= BREAKER_THRESHOLD and not self._breaker_announced:
            self._breaker_until = time.monotonic() + BREAKER_COOLDOWN_SEC
            self._breaker_reason = reason
            self._breaker_announced = True
            self._emit_event(
                f"上游模型服务连续 {self._fail_streak} 次失败，"
                f"暂停调用 {int(BREAKER_COOLDOWN_SEC)} 秒", "ERROR"
            )

    async def chat(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        json_mode: bool = False,
        retries: int = 4,
    ) -> LLMResponse:
        if not self.settings.api_key:
            raise LLMError("未配置 API Key", safe="未配置模型 API Key，请先在设置里填写")
        if self.upstream_blocked:
            raise LLMError(
                f"上游模型服务暂时不可用（{self.upstream_reason or '连续失败'}），"
                "已暂停调用，稍后会自动恢复"
            , safe="上游模型服务暂时不可用，已暂停调用，稍后会自动恢复")
        payload: dict[str, Any] = {
            "model": model or self.settings.item_model,
            "messages": messages,
            "temperature": self.settings.temperature if temperature is None else temperature,
            "max_tokens": self.settings.max_tokens if max_tokens is None else max_tokens,
            "stream": False,
        }
        if json_mode:
            # 大多数兼容实现都支持；不支持的服务商会在下面被宽容解析兜住
            payload["response_format"] = {"type": "json_object"}

        last_error: Exception | None = None
        # 400 且带了 response_format 时，允许“去掉该参数重试一次”。
        # 部分兼容端点对 response_format 直接报 400；降级后多数能正常返回 JSON。
        downgrade_attempted = False
        async with self._sem:
            attempt = 0
            retries_used = 0
            started = time.monotonic()
            while attempt < retries:
                self._check_budget()
                try:
                    resp = await self.client.post(
                        f"{self.settings.base_url}/chat/completions", json=payload
                    )
                except httpx.HTTPError as exc:
                    self._note_upstream_failure(f"网络 {safe_error(exc)}")
                    limit = 2 if self._fail_streak >= 2 else retries
                    delay = min(30.0, 2 ** attempt) + random.uniform(0, 0.8)
                    last_error = LLMError(f"网络错误：{exc}", safe="模型请求网络错误，请检查网络或代理")
                    retries_used += 1
                    self._emit_event(
                        f"模型网络异常（{safe_error(exc)}），等待 {delay:.1f} 秒后重试（{attempt + 1}/{limit}）"
                        if attempt + 1 < limit else f"模型网络异常（{safe_error(exc)}），重试次数已用尽"
                    )
                    await asyncio.sleep(delay)
                    attempt += 1
                    if attempt >= limit:
                        break
                    continue

                if resp.status_code == 400 and json_mode and not downgrade_attempted \
                        and "response_format" in payload:
                    # 上游不接受 response_format：去掉后重试一次（不占用重试次数）
                    payload.pop("response_format", None)
                    downgrade_attempted = True
                    last_error = LLMError(
                        f"上游拒绝 response_format（HTTP 400），已降级重试：{resp.text[:200]}",
                        safe="上游拒绝指定响应格式（HTTP 400），已改用纯文本重试",
                    )
                    self._emit_event("上游拒绝指定响应格式（HTTP 400），改用纯文本 JSON 重试")
                    continue

                if resp.status_code == 429 or resp.status_code >= 500:
                    retry_after = parse_retry_after(resp.headers.get("retry-after"))
                    if resp.status_code >= 500:
                        self._note_upstream_failure(f"HTTP {resp.status_code}")
                    limit = 2 if (resp.status_code >= 500 and self._fail_streak >= 2) else retries
                    delay = (
                        retry_after
                        if retry_after is not None
                        else min(20.0 if resp.status_code >= 500 else 45.0,
                                 2 ** attempt) + random.uniform(0, 1.0)
                    )
                    retries_used += 1
                    kind = "触发限流" if resp.status_code == 429 else "上游服务异常"
                    self._emit_event(
                        f"{kind}（HTTP {resp.status_code}），等待 {delay:.1f} 秒后重试（{attempt + 1}/{limit}）"
                        if attempt + 1 < limit else f"{kind}（HTTP {resp.status_code}），重试次数已用尽"
                    )
                    await asyncio.sleep(delay)
                    last_error = LLMError(
                        f"上游限流/错误 HTTP {resp.status_code}: {resp.text[:200]}",
                        safe=f"上游限流或服务异常（HTTP {resp.status_code}），重试次数已用尽",
                    )
                    attempt += 1
                    if attempt >= limit:
                        break
                    continue

                if resp.status_code >= 400:
                    self._emit_event(f"模型请求失败（HTTP {resp.status_code}）", "ERROR")
                    raise LLMError(
                        f"LLM 请求失败 HTTP {resp.status_code}: {resp.text[:500]}",
                        safe=f"模型请求失败（HTTP {resp.status_code}）",
                    )

                data = resp.json()
                choices = data.get("choices") or []
                if not choices:
                    self._emit_event("模型响应缺少候选项" + ("，准备重试" if attempt + 1 < retries else "，重试次数已用尽"))
                    last_error = LLMError(f"响应缺少 choices: {str(data)[:300]}",
                                          safe="模型返回内容缺少候选项（choices）")
                    retries_used += 1
                    attempt += 1
                    continue
                content = (choices[0].get("message") or {}).get("content") or ""
                if isinstance(content, list):
                    content = ''.join(p['text'] for p in content if isinstance(p, dict) and isinstance(p.get('text'), str))
                if not isinstance(content, str):
                    content = ''
                usage_raw = data.get("usage") or {}
                usage = Usage(
                    prompt_tokens=int(usage_raw.get("prompt_tokens") or 0),
                    completion_tokens=int(usage_raw.get("completion_tokens") or 0),
                )
                self._note_upstream_ok()
                self.usage.add(usage)
                duration_ms = int((time.monotonic() - started) * 1000)
                self._emit_usage({
                    "model": str(payload.get("model") or self.settings.item_model),
                    "prompt_tokens": usage.prompt_tokens,
                    "completion_tokens": usage.completion_tokens,
                    "total_tokens": usage.total,
                    "duration_ms": duration_ms,
                    "retries": retries_used,
                })
                return LLMResponse(text=content, usage=usage, raw=data)

        raise last_error or LLMError("LLM 请求失败", safe="模型请求失败")

    def _check_budget(self) -> None:
        """单日 token 预算闸门：0/未设置表示不限制。"""
        limit = int(getattr(self.settings, "max_daily_tokens", 0) or 0)
        if limit > 0 and self.usage.total >= limit:
            raise LLMError(
                f"已达单日 token 预算上限（已用 {self.usage.total} / 上限 {limit}），"
                "为避免继续产生费用，本次不再发起新的模型请求。"
            , safe="已达单日 token 预算上限，本次不再请求模型")

    async def chat_json(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        retries: int = 4,
        repair_attempts: int = 1,
        repair_prompt: str | None = None,
        required_text: str | None = None,
    ) -> tuple[Any, LLMResponse]:
        """要求 JSON 输出；解析失败时追加一次“只输出 JSON”修复请求。"""
        response = await self.chat(
            messages, model=model, temperature=temperature,
            max_tokens=max_tokens, json_mode=True, retries=retries,
        )
        limit = self.settings.max_tokens if max_tokens is None else max_tokens
        try:
            return _json_object(response, limit, required_text), response
        except LLMError as exc:
            if repair_attempts <= 0:
                raise
            self._emit_event(f"{exc}，重新生成精简 JSON")
        # 重用原始材料，避免把截断的长回复再次送入模型。
        instruction = ("重新生成完整的 JSON 对象，保留要求的字段。每个要点限一句，摘要限 120 字，"
                       "缺少依据的列表用 []。只返回 JSON，字符串中的换行和双引号必须转义。")
        if repair_prompt and messages and messages[-1]['role'] == 'user':
            repair_messages = messages[:-1] + [{**messages[-1], 'content': repair_prompt}]
        elif messages and messages[-1]['role'] == 'user':
            content = messages[-1]['content']
            updated = (content + [{'type': 'text', 'text': instruction}] if isinstance(content, list)
                       else f'{content}\n\n{instruction}')
            repair_messages = messages[:-1] + [{**messages[-1], 'content': updated}]
        else:
            repair_messages = messages + [{'role': 'user', 'content': instruction}]
        try:
            fixed = await self.chat(
                repair_messages, model=model, temperature=0.0,
                max_tokens=max_tokens, json_mode=True, retries=retries,
            )
        except LLMError as exc:
            exc.usage = response.usage
            raise
        try:
            result = _json_object(fixed, limit, required_text)
        except LLMError as exc:
            fixed.usage.add(response.usage)
            self._emit_event(f"JSON 重试失败（{exc}）", "ERROR")
            raise
        fixed.usage.add(response.usage)
        self._emit_event("JSON 重试成功", "INFO")
        return result, fixed

    @property
    def has_vision(self) -> bool:
        return bool(self.settings.vision_model)


def image_message(text: str, images: list[str]) -> dict[str, Any]:
    """构造包含图片的 user 消息（data URL 或 https URL 均可）。"""
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for url in images:
        content.append({"type": "image_url", "image_url": {"url": url}})
    return {"role": "user", "content": content}
