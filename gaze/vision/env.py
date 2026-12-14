"""画面采样环境自检：ffmpeg 在哪、版本多少、本地视频来源是否配置。

单独成模块的原因：这里要探测外部命令版本（会起子进程），而
``vision/sampler.py`` 与 ``transcript/pipeline.py`` 有一条「禁止出现直接
子进程调用」的静态审查；把探测放在这里，采样器里只保留纯逻辑。
"""

from __future__ import annotations

import shutil
import subprocess
from typing import Any

from ..config import VisionSettings

VERSION_TIMEOUT_SEC = 5


def _ffmpeg_version(path: str) -> str:
    try:
        result = subprocess.run([path, "-version"], capture_output=True, timeout=VERSION_TIMEOUT_SEC)
    except Exception:
        return ""
    first = (result.stdout or b"").decode("utf-8", "replace").splitlines()
    return first[0].strip() if first else ""


def describe_vision_environment(settings: VisionSettings) -> dict[str, Any]:
    """回答「我装了 ffmpeg，为什么还是取不到帧」。"""
    wanted = settings.ffmpeg or "ffmpeg"
    path = shutil.which(wanted) or ""
    source = "dir" if settings.video_dir else ("cmd" if settings.video_cmd else "")
    reason = ""
    if not path:
        reason = (f"未找到 ffmpeg（查找的是 {wanted}）——画面采样需要本机 ffmpeg，"
                  "可在 config.toml 的 [vision] ffmpeg 指定完整路径")
    elif not source:
        reason = ("未配置本地视频来源——画面采样需要视频文件，"
                  "请设置 [vision] video_dir（目录内放 {bvid}.mp4）或 video_cmd")
    return {
        "ffmpeg": path,
        "ffmpeg_version": _ffmpeg_version(path) if path else "",
        "video_source": source,
        "video_dir": settings.video_dir,
        "video_cmd_configured": bool(settings.video_cmd),
        "ready": bool(path) and bool(source),
        "reason": reason,
        "enabled": bool(settings.enabled),
    }