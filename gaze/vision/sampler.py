"""采样理解：当正文不足时，用关键帧 + 多模态模型补足“画面信息”。

为什么需要它
------------
用户提出的思路——**大模型读不了完整视频时，就采样分析，再和字幕结合**——是
本项目处理长视频与无字幕视频的核心策略。实现上分三步：

1. **选点**：按均匀间隔 + 画面变化检测选出不超过 N 个时间点，避免只抽到
   片头/片尾；用户观看过的那一段优先加密采样（“你实际看到的内容”更要总结）。
2. **取帧**：通过可插拔的 ``frame_fetcher`` 获取对应时间点的截图；
3. **看图**：把同一时间窗口内的字幕片段与帧一起交给多模态模型，让模型结合
   “画面 + 这段在说什么”输出该片段的要点——这正是“采样 + 与字幕结合”。

另外，逐帧描述会被聚合成 ``visual`` 结论，既给单视频总结用，也会参与
广告/口播推广段的识别（画面出现商品页、扫码引导等信号）。

未配置视觉模型或没有取帧能力时，整条通道自动跳过，不会阻塞日报生成。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Protocol

from ..config import VisionSettings
from ..llm.client import LLMClient, image_message
from ..transcript.pipeline import Transcript

FRAME_PROMPT = """你在帮我总结一个 B站视频。下面给你若干张“视频画面截图”和同一时间点的字幕。

已知视频信息：
标题：{title}
UP主：{up}
总时长：{duration}

请你逐张观察画面，并结合字幕回答：
1. 画面在这一刻在展示什么（PPT/代码/图表/实物/口播/剪辑画面/商品页…）；
2. 这段画面与字幕内容是否一致，是否补充了字幕里没有的信息（例如图表里的数字、代码里的库名、产品名）；
3. 若出现明显的广告、口播推广、带货链接、二维码、优惠信息，请明确指出来。

只输出一个 JSON 对象：
{{
  "segments": [
    {{"ts": "03:12", "visual": "画面描述（40字内）", "says": "这段在讲什么（30字内）", "extra": "字幕之外的关键信息，没有就写空字符串"}}
  ],
  "ads": [{{"ts": "12:40", "why": "判断依据"}}],
  "overall_visual": "整体画面的类型判断，例如“技术讲解配代码演示”"
}}
"""


class FrameFetcher(Protocol):
    async def fetch(self, bvid: str, timestamps: list[float], out_dir: Path) -> dict[float, Path]:
        ...


@dataclass
class FrameNote:
    ts: float
    label: str
    visual: str
    says: str
    extra: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"ts": round(self.ts, 2), "label": self.label, "visual": self.visual,
                "says": self.says, "extra": self.extra}


@dataclass
class VisualResult:
    frames: list[FrameNote] = field(default_factory=list)
    ads: list[dict[str, Any]] = field(default_factory=list)
    overall: str = ""
    model: str = ""
    skipped_reason: str = ""

    @property
    def summary(self) -> str:
        """压成一段可放进提示词的画面信息。"""
        if not self.frames:
            return ""
        parts = [f"[{f.label}] {f.visual}｜{f.says}" for f in self.frames]
        text = "；".join(parts)
        if self.overall:
            text = f"{self.overall}：{text}"
        return text


def mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


class FFmpegFrameFetcher:
    """用 ffmpeg 从本地视频文件抽帧。

    出于合规考虑，本项目不内置视频下载；如果你已经有本地文件或合法的获取
    方式，设置 ``GAZE_VIDEO_DIR``（目录内为 ``{bvid}.mp4``）或
    ``GAZE_VIDEO_CMD``（支持 {bvid} {out} 占位符）即可启用。
    """

    def __init__(self, *, video_dir: str | None = None, video_cmd: str | None = None):
        self.video_dir = video_dir or os.environ.get("GAZE_VIDEO_DIR", "")
        self.video_cmd = video_cmd or os.environ.get("GAZE_VIDEO_CMD", "")

    @property
    def available(self) -> bool:
        return bool(shutil.which("ffmpeg")) and bool(self.video_dir or self.video_cmd)

    async def _resolve_media(self, bvid: str, work: Path) -> Path | None:
        if self.video_dir:
            candidate = Path(self.video_dir) / f"{bvid}.mp4"
            if candidate.exists():
                return candidate
        if self.video_cmd:
            out = work / f"{bvid}.mp4"
            proc = await asyncio.create_subprocess_shell(
                self.video_cmd.format(bvid=bvid, out=str(out)),
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
            await proc.communicate()
            if out.exists():
                return out
        return None

    async def fetch(self, bvid: str, timestamps: list[float], out_dir: Path) -> dict[float, Path]:
        if not self.available:
            return {}
        work = Path(tempfile.mkdtemp(prefix=f"gaze-video-{bvid}-"))
        media = await self._resolve_media(bvid, work)
        if media is None:
            return {}
        frames: dict[float, Path] = {}
        for idx, ts in enumerate(timestamps):
            out = out_dir / f"{bvid}_{idx:02d}.jpg"
            cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-ss", str(max(0.0, ts)), "-i", str(media),
                "-frames:v", "1", "-vf", "scale='min(1280,iw)':-2", str(out),
            ]
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            await proc.communicate()
            if out.exists() and out.stat().st_size > 0:
                frames[ts] = out
        return frames


def plan_timestamps(
    duration: int,
    settings: VisionSettings,
    *,
    watched_seconds: int = 0,
) -> list[float]:
    """按「采样间隔」选点：每 sample_interval_sec 秒取一帧。

    跳过片头 3% 与片尾 3%（通常是片头动画和结尾卡），
    再用 ``max_frames`` 兜底——否则 30 分钟视频按 0.1s 采样会算出上万张，
    既跑不动也会把 token 烧穿。
    """
    if duration <= 0:
        return []

    step = max(0.1, float(settings.sample_interval_sec or 2.0))
    start = duration * 0.03
    end = duration * 0.97
    span = max(1.0, end - start)

    points: list[float] = []
    cursor = start
    # 浮点累加容易漂移，用序号乘步长更稳
    index = 0
    while True:
        cursor = start + index * step
        if cursor >= end or len(points) >= settings.max_frames:
            break
        points.append(round(cursor, 2))
        index += 1

    if not points:
        points = [round(span / 2 + start, 2)]

    # 用户只看了前一段时，在实际看过的地方补几个点（当作“重点区域”）
    if 0 < watched_seconds < duration * 0.9 and len(points) < settings.max_frames:
        extra = [watched_seconds * 0.4, watched_seconds * 0.8]
        for ts in extra:
            if ts >= start and all(abs(ts - p) > step for p in points):
                points.append(round(ts, 2))
        points = sorted(set(points))[: settings.max_frames]

    return points


def align_transcript(transcript: Transcript, ts: float, window: float = 45.0) -> str:
    """取某个时间点附近窗口内的字幕，用来和帧配对。"""
    if not transcript.segments:
        return ""
    lo, hi = ts - window, ts + window
    picked = [seg["text"] for seg in transcript.segments if lo <= seg["start"] <= hi]
    if not picked:
        # 窗口内没字（比如纯音乐段），退化为取最近的一段
        nearest = min(transcript.segments, key=lambda s: abs(s["start"] - ts))
        picked = [nearest["text"]]
    return "".join(picked)[:400]


async def analyze_frames(
    *,
    llm: LLMClient,
    settings: VisionSettings,
    title: str,
    up_name: str,
    duration: int,
    transcript: Transcript,
    frame_paths: dict[float, Path],
) -> VisualResult:
    if not frame_paths:
        return VisualResult(skipped_reason="未获取到关键帧")
    if not llm.has_vision:
        return VisualResult(skipped_reason="未配置多模态模型（[llm] vision_model 为空）")

    ordered = sorted(frame_paths.items())
    notes: list[FrameNote] = []
    ads: list[dict[str, Any]] = []
    overall = ""

    batch_size = max(1, settings.frames_per_request)
    for i in range(0, len(ordered), batch_size):
        batch = ordered[i: i + batch_size]
        lines = []
        images = []
        for ts, path in batch:
            label = mmss(ts)
            lines.append(f"- 时间点 {label}｜字幕：{align_transcript(transcript, ts) or '（无字幕）'}")
            images.append(_data_url(path, settings.frame_long_edge))
        prompt = FRAME_PROMPT.format(title=title, up=up_name, duration=mmss(duration))
        prompt += "\n\n本次时间点与对应字幕：\n" + "\n".join(lines)
        try:
            data, _resp = await llm.chat_json(
                [
                    {"role": "system", "content": "你是严谨的视频内容分析助手，只依据给定画面和字幕作答。"},
                    image_message(prompt, images),
                ],
                model=llm.settings.vision_model,
                temperature=0.2,
                max_tokens=1600,
            )
        except Exception:
            continue
        for seg in (data.get("segments") or []) if isinstance(data, dict) else []:
            ts_label = str(seg.get("ts") or "")
            notes.append(FrameNote(
                ts=_label_to_sec(ts_label, batch[0][0]),
                label=ts_label or mmss(batch[0][0]),
                visual=str(seg.get("visual") or "")[:200],
                says=str(seg.get("says") or "")[:200],
                extra=str(seg.get("extra") or "")[:300],
            ))
        if isinstance(data, dict):
            for ad in data.get("ads") or []:
                if isinstance(ad, dict):
                    ads.append({"ts": str(ad.get("ts") or ""), "why": str(ad.get("why") or "")[:200]})
            overall = overall or str(data.get("overall_visual") or "")

    return VisualResult(
        frames=notes, ads=ads, overall=overall, model=llm.settings.vision_model,
        skipped_reason="" if notes else "多模态调用未返回有效结果",
    )


def _label_to_sec(label: str, fallback: float) -> float:
    try:
        mm, ss = label.split(":")[:2]
        return float(int(mm) * 60 + int(ss))
    except (ValueError, AttributeError):
        return fallback


def _data_url(path: Path, long_edge: int) -> str:
    import base64

    raw = path.read_bytes()
    mime = "image/jpeg"
    if path.suffix.lower() == ".png":
        mime = "image/png"
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


async def run_visual_stage(
    *,
    llm: LLMClient | None,
    settings: VisionSettings,
    bvid: str,
    title: str,
    up_name: str,
    duration: int,
    transcript: Transcript,
    watched_seconds: int,
    frame_fetcher: FrameFetcher | None,
    out_dir: Path,
) -> VisualResult:
    if not settings.enabled:
        return VisualResult(skipped_reason="视觉通道已关闭")
    if llm is None or not llm.has_vision:
        return VisualResult(skipped_reason="未配置多模态模型")
    if frame_fetcher is None:
        return VisualResult(skipped_reason="未配置取帧方式（GAZE_VIDEO_DIR / GAZE_VIDEO_CMD）")
    points = plan_timestamps(duration, settings, watched_seconds=watched_seconds)
    out_dir.mkdir(parents=True, exist_ok=True)
    frames = await frame_fetcher.fetch(bvid, points, out_dir)
    if not frames:
        return VisualResult(skipped_reason="取帧失败（ffmpeg 或视频源不可用）")
    return await analyze_frames(
        llm=llm, settings=settings, title=title, up_name=up_name, duration=duration,
        transcript=transcript, frame_paths=frames,
    )
