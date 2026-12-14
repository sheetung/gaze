"""画面采样环境自检：默认用官方预览图，需要登录信息与 ffmpeg（裁图）。"""

from __future__ import annotations

import shutil
import subprocess
from typing import Any

from ..config import BilibiliSettings, VisionSettings

VERSION_TIMEOUT_SEC = 5


def _has_pillow() -> bool:
    try:
        from PIL import Image  # noqa: F401

        return True
    except Exception:
        return False


def _ffmpeg_version(path: str) -> str:
    try:
        result = subprocess.run([path, "-version"], capture_output=True, timeout=VERSION_TIMEOUT_SEC)
    except Exception:
        return ""
    first = (result.stdout or b"").decode("utf-8", "replace").splitlines()
    return first[0].strip() if first else ""


def describe_vision_environment(settings: VisionSettings,
                                bilibili: BilibiliSettings | None = None) -> dict[str, Any]:
    """回答「画面采样现在能不能用、缺什么」。

    默认来源是 B 站官方预览图：只要登录信息 + ffmpeg 就能用，不需要视频文件；
    若用户显式配置了本地视频目录/命令（高级用法），则走本地来源。
    """
    wanted = settings.ffmpeg or "ffmpeg"
    path = shutil.which(wanted) or ""
    if settings.video_dir:
        source = "dir"
    elif settings.video_cmd:
        source = "cmd"
    else:
        source = "snapshot"

    reason = ""
    if source == "snapshot":
        if bilibili is not None and not bilibili.sessdata:
            reason = "需要 B 站登录信息"
        elif not _has_pillow():
            reason = "缺少图像处理组件 Pillow"
    elif not path:
        reason = f"未找到 ffmpeg（查找的是 {wanted}）"
    elif source == "dir" and not settings.video_dir:
        reason = "未配置本地视频目录"

    return {
        "ffmpeg": path,
        "ffmpeg_version": _ffmpeg_version(path) if path else "",
        "video_source": source,
        "video_dir": settings.video_dir,
        "video_cmd_configured": bool(settings.video_cmd),
        "ready": not reason,
        "reason": reason,
        "enabled": bool(settings.enabled),
    }