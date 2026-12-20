"""进度回调保持字符串兼容。只用固定模板和计数构造分享文案。"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Callable, Iterator

import httpx


current_item = ContextVar("progress_item", default="")
current_stage = ContextVar("progress_stage", default="模型")
current_progress: ContextVar[Callable[[str], None] | None] = ContextVar("progress", default=None)


class ProgressEvent(str):
    safe: str
    stage: str
    level: str
    item: str

    def __new__(cls, message: str, *, safe: str, stage: str, level: str = "INFO",
                item: str | None = None) -> ProgressEvent:
        event = super().__new__(cls, message)
        event.safe = safe
        event.stage = stage
        event.level = level
        event.item = current_item.get() if item is None else item
        return event


@contextmanager
def progress_stage(stage: str, callback: Callable[[str], None]) -> Iterator[None]:
    """子协程继承当前阶段，调用结束后恢复外层上下文。"""
    stage_token = current_stage.set(stage)
    callback_token = current_progress.set(callback)
    try:
        yield
    finally:
        current_progress.reset(callback_token)
        current_stage.reset(stage_token)


def safe_error(exc: Exception) -> str:
    """仅返回已知类型，避免记录动态类名、路径、请求地址或异常正文。"""
    # 自家异常可提供不含正文的固定说明（业务码 + 处理建议）。
    text = getattr(exc, 'safe_message', None)
    if isinstance(text, str) and text:
        return text
    for kind in (httpx.ReadTimeout, httpx.ConnectTimeout, httpx.TimeoutException,
                 httpx.ConnectError, httpx.HTTPError, TimeoutError, FileNotFoundError,
                 PermissionError, OSError, ValueError, TypeError, RuntimeError):
        if isinstance(exc, kind):
            return kind.__name__
    return "未知异常"


def visual_log(message: str, level: str = 'INFO') -> None:
    callback = current_progress.get()
    if callback is not None:
        callback(ProgressEvent(message, safe=message, stage='视觉', level=level))


def count(value: object) -> int:
    return value if type(value) is int and 0 <= value < 10**12 else 0
