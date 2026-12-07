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
import random
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

from ..config import LLMSettings


class LLMError(RuntimeError):
    pass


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
        raise LLMError("模型返回为空")
    stripped = text.strip()
    fence = re.match(r"^```(?:json)?\s*(.*?)\s*```$", stripped, re.S)
    if fence:
        stripped = fence.group(1).strip()
    try:
        return json.loads(stripped)
    except json.JSONDecodeError:
        pass
    # 退化为“找第一个平衡的 {...} 或 [...]”
    for opener, closer in (("{", "}"), ("[", "]")):
        start = stripped.find(opener)
        if start == -1:
            continue
        depth = 0
        in_str = False
        escape = False
        for idx in range(start, len(stripped)):
            ch = stripped[idx]
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == '"':
                    in_str = False
                continue
            if ch == '"':
                in_str = True
            elif ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
                if depth == 0:
                    candidate = stripped[start: idx + 1]
                    try:
                        return json.loads(candidate)
                    except json.JSONDecodeError:
                        break
    raise LLMError(f"无法解析模型返回的 JSON：{text[:300]}")


class LLMClient:
    def __init__(
        self,
        settings: LLMSettings,
        *,
        max_concurrency: int = 3,
        client: httpx.AsyncClient | None = None,
    ):
        self.settings = settings
        self.usage = Usage()
        self._sem = asyncio.Semaphore(max(1, max_concurrency))
        self._client = client
        self._own_client = client is None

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
            raise LLMError("未配置 API Key")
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
        async with self._sem:
            for attempt in range(retries):
                try:
                    resp = await self.client.post(
                        f"{self.settings.base_url}/chat/completions", json=payload
                    )
                except httpx.HTTPError as exc:
                    last_error = LLMError(f"网络错误：{exc}")
                    await asyncio.sleep(min(30.0, 2 ** attempt) + random.uniform(0, 0.8))
                    continue

                if resp.status_code == 429 or resp.status_code >= 500:
                    retry_after = float(resp.headers.get("retry-after") or 0) or None
                    delay = retry_after or min(45.0, 2 ** attempt) + random.uniform(0, 1.0)
                    await asyncio.sleep(delay)
                    last_error = LLMError(
                        f"上游限流/错误 HTTP {resp.status_code}: {resp.text[:200]}"
                    )
                    continue

                if resp.status_code >= 400:
                    raise LLMError(
                        f"LLM 请求失败 HTTP {resp.status_code}: {resp.text[:500]}"
                    )

                data = resp.json()
                choices = data.get("choices") or []
                if not choices:
                    last_error = LLMError(f"响应缺少 choices: {str(data)[:300]}")
                    continue
                content = (choices[0].get("message") or {}).get("content") or ""
                usage_raw = data.get("usage") or {}
                usage = Usage(
                    prompt_tokens=int(usage_raw.get("prompt_tokens") or 0),
                    completion_tokens=int(usage_raw.get("completion_tokens") or 0),
                )
                self.usage.add(usage)
                return LLMResponse(text=content, usage=usage, raw=data)

        raise last_error or LLMError("LLM 请求失败")

    async def chat_json(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        retries: int = 4,
        repair_attempts: int = 1,
    ) -> tuple[Any, LLMResponse]:
        """要求 JSON 输出；解析失败时追加一次“只输出 JSON”修复请求。"""
        response = await self.chat(
            messages, model=model, temperature=temperature,
            max_tokens=max_tokens, json_mode=True, retries=retries,
        )
        try:
            return extract_json(response.text), response
        except LLMError:
            if repair_attempts <= 0:
                raise
            repair_messages = messages + [
                {"role": "assistant", "content": response.text},
                {"role": "user", "content": "上一条输出不是合法 JSON。请只输出一个合法 JSON 对象，不要任何解释和代码围栏。"},
            ]
            fixed = await self.chat(
                repair_messages, model=model, temperature=0.0,
                max_tokens=max_tokens, json_mode=True, retries=retries,
            )
            return extract_json(fixed.text), fixed

    @property
    def has_vision(self) -> bool:
        return bool(self.settings.vision_model)


def image_message(text: str, images: list[str]) -> dict[str, Any]:
    """构造包含图片的 user 消息（data URL 或 https URL 均可）。"""
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    for url in images:
        content.append({"type": "image_url", "image_url": {"url": url}})
    return {"role": "user", "content": content}
