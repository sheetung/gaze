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

外部命令与配置约定（审查 P0 / P2）
--------------------------------
* ffmpeg / 视频获取命令一律走 ``create_subprocess_exec``（**不用 shell**）：命令字符串
  先 :func:`shlex.split` 成参数列表，含空格的路径不会被拆断，也没有命令注入面。
* 外部来源的 ``bvid`` 先用 :data:`BVID_PATTERN` 校验，非法即抛明确错误。
* 可能挂起的调用（解析视频源、场景检测、抽帧）统一加超时，超时后 kill + 收尸。
* 解析视频源用的临时目录由 :class:`FFmpegFrameFetcher` 统一管理，``close()`` /
  析构时清理；外部下载得到的媒体文件在 fetcher 生命周期内复用，结束时一并删除。
* **``frame_long_edge`` 必须真正生效**：既限制 ffmpeg 抽帧的缩放，也在送模型前
  对图片做一次兜底缩放（见 :func:`_data_url`），保证模型看到的是“按配置缩放后”的图。
"""

from __future__ import annotations

import asyncio
import base64
import io
import os
import re
import shutil
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from ..config import VisionSettings
from ..core.media import ProviderStop, TextEvidence
from ..llm.client import LLMClient, LLMError, image_message
from ..progress import count, safe_error, visual_log as _visual_log
from ..transcript.pipeline import (
    DEFAULT_MEDIA_TIMEOUT_SEC,
    MEDIA_TIMEOUT_ENV,
    Transcript,
    _env_seconds,
    _run_command,
    require_bvid,
    split_command,
)

FRAME_PROMPT = """你在帮我总结一个视频。下面给你若干张“视频画面截图”和同一时间点的字幕。

已知视频信息：
标题：{title}
作者：{up}
总时长：{duration}

请你逐张观察画面，并结合字幕回答：
1. 画面在这一刻在展示什么（PPT/代码/图表/实物/口播/剪辑画面/商品页…）；
2. 这段画面与字幕内容是否一致，是否补充了字幕里没有的信息（例如图表里的数字、代码里的库名、产品名）；
3. 若出现明显的广告、口播推广、带货链接、二维码、优惠信息，请明确指出来。

按图片顺序每张只写一条 segments，ts 必须原样使用所列时间点，不要增加时间点。只输出一个 JSON 对象：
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


# -------------------------------------------------------------- 图像缩放
def scale_cap_filter(long_edge: int) -> str:
    """生成“最长边不超过 ``long_edge``、保持比例、不放大”的 ffmpeg 滤镜。

    原实现是 ``scale='min(1280,iw)':-2``：只限制宽度，竖屏/高图会被放宽。
    这里同时限制宽高，且用 ``trunc(...,2)`` 保证偶数尺寸（yuv420p 要求）。
    """
    edge = max(1, int(long_edge))
    return (
        f"scale='trunc(min({edge},iw)/2)*2':"
        f"'trunc(min({edge},ih)/2)*2':force_original_aspect_ratio=decrease"
    )


def _downscale_image(raw: bytes, long_edge: int) -> bytes | None:
    """把图片最长边缩到 ``long_edge`` 以内，返回缩放后的字节。

    返回 ``None`` 表示“无需/无法缩放，用原图”：已满足尺寸、没装 Pillow、
    受像素上限保护、或解码失败。**绝不因缩放失败把整条视觉通道弄挂。**
    """
    edge = max(1, int(long_edge))
    try:
        from PIL import Image  # type: ignore

        Image.MAX_IMAGE_PIXELS = 80_000_000
        with Image.open(io.BytesIO(raw)) as im:
            width, height = im.size
            if max(width, height) <= edge:
                return None
            scale = edge / float(max(width, height))
            new_size = (max(1, int(width * scale)), max(1, int(height * scale)))
            resized = im.resize(new_size, Image.LANCZOS)
            fmt = "PNG" if (im.mode in ("RGBA", "LA", "P")) else "JPEG"
            if fmt == "JPEG" and resized.mode not in ("RGB", "L"):
                resized = resized.convert("RGB")
            out = io.BytesIO()
            resized.save(out, format=fmt, quality=85)
            return out.getvalue()
    except Exception:
        return None


def _detect_image_mime(raw: bytes, fallback: str = "image/jpeg") -> str:
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    return fallback


def _data_url(path: Path, long_edge: int = 0) -> str:
    """读图并编码成 data URL；``long_edge>0`` 时先按配置缩放（送模型前必做）。"""
    raw = path.read_bytes()
    mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
    if long_edge and long_edge > 0:
        scaled = _downscale_image(raw, long_edge)
        if scaled is not None:
            raw = scaled
            mime = _detect_image_mime(raw, mime)
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


class FFmpegFrameFetcher:
    """用 ffmpeg 从本地视频文件抽帧。

    出于合规考虑，本项目不内置视频下载；如果你已经有本地文件或合法的获取
    方式，设置 ``GAZE_VIDEO_DIR``（目录内为 ``{bvid}.mp4``）或
    ``GAZE_VIDEO_CMD``（支持 {bvid} {out} 占位符）即可启用。

    ``frame_long_edge`` 可由 :func:`run_visual_stage` 在取帧前注入；缺省时按 1280
    兜底，最终仍会由 :func:`_data_url` 按配置对送模型的图片再缩放一次。
    """

    def __init__(self, *, video_dir: str | None = None, video_cmd: str | None = None,
                 ffmpeg: str | None = None, timeout: float | None = None):
        self.video_dir = video_dir or os.environ.get("GAZE_VIDEO_DIR", "")
        self.video_cmd = video_cmd or os.environ.get("GAZE_VIDEO_CMD", "")
        self.ffmpeg = ffmpeg or os.environ.get("GAZE_FFMPEG", "") or "ffmpeg"
        # 最近一次失败的具体原因（供日志和面板展示，而不是一句笼统的“不可用”）
        self.last_error = ""
        self.timeout = (
            timeout if timeout is not None
            else _env_seconds(MEDIA_TIMEOUT_ENV, DEFAULT_MEDIA_TIMEOUT_SEC)
        )
        self.frame_long_edge: int | None = None
        self._media_cache: dict[str, Path | None] = {}
        # 视频源下载目录。由 fetcher 自己持有，close()/析构时一并清理。
        self._work_dir: tempfile.TemporaryDirectory[str] | None = None

    @property
    def ffmpeg_path(self) -> str | None:
        """解析后的 ffmpeg 路径；找不到返回 None。"""
        return shutil.which(self.ffmpeg or "ffmpeg")

    @property
    def available(self) -> bool:
        return bool(self.ffmpeg_path) and bool(self.video_dir or self.video_cmd)

    def unavailable_reason(self) -> str | None:
        """说明为什么抽不了帧；可用时返回 None。文案要能指导用户去修。"""
        if not self.ffmpeg_path:
            return (f"未找到 ffmpeg（查找的是 {self.ffmpeg or 'ffmpeg'}）——"
                    "画面采样需要本机 ffmpeg，可在 config.toml 的 [vision] ffmpeg 指定完整路径")
        if not (self.video_dir or self.video_cmd):
            return ("未配置本地视频来源——画面采样需要视频文件，"
                    "请设置 [vision] video_dir（目录内放 {bvid}.mp4）或 video_cmd")
        return None

    def describe_environment(self) -> dict[str, Any]:
        """给面板用的自检信息；探测 ffmpeg 版本放在 vision/env.py（那里允许起子进程）。"""
        from .env import describe_vision_environment

        settings = VisionSettings(
            enabled=True, max_frames=1, min_interval_sec=1, scene_detect=False,
            frame_long_edge=720, frames_per_request=1,
            run_when_transcript_chars_below=0, run_when_subtitle_coverage_below=0.0,
            video_dir=self.video_dir, video_cmd=self.video_cmd, ffmpeg=self.ffmpeg,
        )
        return describe_vision_environment(settings)

    # -- 生命周期：临时目录在这里统一回收 ---------------------------------
    def _ensure_work_dir(self) -> Path:
        if self._work_dir is None:
            self._work_dir = tempfile.TemporaryDirectory(prefix="gaze-video-")
        return Path(self._work_dir.name)

    def close(self) -> None:
        """清掉下载的媒体与临时目录（幂等，可多次调用）。

        只清自己下载到临时目录里的文件；``GAZE_VIDEO_DIR`` 里的用户文件不动，
        只清缓存引用。
        """
        self._media_cache = {}
        work = self._work_dir
        self._work_dir = None
        if work is not None:
            try:
                work.cleanup()
            except Exception:
                pass

    def __del__(self):  # pragma: no cover - 解释器退出时兜底
        try:
            self.close()
        except Exception:
            pass

    async def _resolve_media(self, bvid: str, work: Path) -> Path | None:
        bvid = require_bvid(bvid, error_cls=ValueError)
        if self.video_dir:
            candidate = Path(self.video_dir) / f"{bvid}.mp4"
            if candidate.exists():
                return candidate
        if self.video_cmd:
            out = work / f"{bvid}.mp4"
            try:
                template = self.video_cmd.format(bvid=bvid, out=str(out),
                                                 aid="", cid="")
            except (KeyError, IndexError, ValueError) as exc:
                raise ValueError(f"视频获取命令格式化失败：{exc}") from exc
            try:
                argv = split_command(template)
            except ValueError as exc:
                raise ValueError(f"视频获取命令无法解析：{exc}") from exc
            if not argv:
                return None
            try:
                code, err = await _run_command(
                    argv, timeout=self.timeout, error_cls=RuntimeError,
                    what="视频获取命令",
                )
            except (RuntimeError, OSError) as exc:
                self.last_error = f"取视频命令失败：{exc}"
                return None
            if code == 0 and out.exists() and out.stat().st_size > 0:
                return out
            tail = (err or b"").decode("utf-8", "replace").strip().splitlines()
            self.last_error = ("取视频命令没有产出文件"
                               + (f"：{tail[-1][:160]}" if tail else f"（退出码 {code}）"))
            return None
        if self.video_dir:
            self.last_error = f"视频目录里没有 {bvid}.mp4（{self.video_dir}）"
        return None

    async def _media(self, bvid: str) -> Path | None:
        """解析（并缓存）视频文件，避免场景检测和抽帧各下载一次。"""
        bvid = require_bvid(bvid, error_cls=ValueError)
        if bvid in self._media_cache:
            return self._media_cache[bvid]
        work = self._ensure_work_dir()
        media = await self._resolve_media(bvid, work)
        self._media_cache[bvid] = media
        return media

    async def scenes(self, bvid: str, threshold: float = 0.35,
                     limit: int = 400) -> list[float]:
        """用 ffmpeg 场景检测拿到画面切换的时间点（秒）。"""
        # bvid 校验放在 available 之前：非法输入必须报错，而不是被“不可用”吞掉
        require_bvid(bvid, error_cls=ValueError)
        if not self.available:
            return []
        media = await self._media(bvid)
        if media is None:
            return []
        cmd = [
            self.ffmpeg_path or "ffmpeg", "-hide_banner", "-nostats", "-i", str(media),
            "-filter:v", f"select='gt(scene,{threshold})',showinfo",
            "-f", "null", "-",
        ]
        try:
            _code, err = await _run_command(
                cmd, timeout=self.timeout, error_cls=RuntimeError, what="场景检测",
            )
        except (RuntimeError, OSError) as exc:
            self.last_error = f"场景检测失败：{exc}"
            return []
        times = [float(m) for m in re.findall(rb"pts_time:([0-9.]+)", err or b"")]
        return times[:limit]

    async def fetch(self, bvid: str, timestamps: list[float], out_dir: Path) -> dict[float, Path]:
        require_bvid(bvid, error_cls=ValueError)
        if not self.available:
            return {}
        media = await self._media(bvid)
        if media is None:
            return {}
        edge = self.frame_long_edge or 1280
        vf = scale_cap_filter(edge)
        frames: dict[float, Path] = {}
        out_dir.mkdir(parents=True, exist_ok=True)
        for idx, ts in enumerate(timestamps):
            out = out_dir / f"{bvid}_{idx:02d}.jpg"
            cmd = [
                self.ffmpeg_path or "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
                "-ss", str(max(0.0, ts)), "-i", str(media),
                "-frames:v", "1", "-vf", vf, str(out),
            ]
            try:
                code, err = await _run_command(
                    cmd, timeout=self.timeout, error_cls=RuntimeError,
                    what=f"抽帧 @{ts}",
                )
            except (RuntimeError, OSError) as exc:
                self.last_error = f"抽帧失败：{exc}"
                continue
            if out.exists() and out.stat().st_size > 0:
                frames[ts] = out
                continue
            tail = (err or b"").decode("utf-8", "replace").strip().splitlines()
            if tail:
                self.last_error = f"ffmpeg 未能解出画面：{tail[-1][:160]}"
            elif code != 0:
                self.last_error = f"ffmpeg 退出码 {code} 且没有输出画面"
        return frames


def plan_timestamps(
    duration: int,
    settings: VisionSettings,
    *,
    watched_seconds: int = 0,
    scene_times: list[float] | None = None,
) -> list[float]:
    """选关键帧时间点：**场景切换优先，不够再用均匀点补齐**。

    均匀抽帧的问题：画面没变化的地方重复抽（浪费），真正换场景的地方
    可能整段跳过（漏信息）。所以先用 ffmpeg 场景检测拿到"画面变化"的
    时刻，再按 ``min_interval_sec`` 去重，最后用均匀点补满 ``max_frames``
    的预算，保证整片都有覆盖。
    """
    if duration <= 0:
        return []

    start, end = duration * 0.03, duration * 0.97
    span = max(1.0, end - start)
    budget = max(1, settings.max_frames)
    gap = max(1.0, float(settings.min_interval_sec))

    picked: list[float] = []

    # 1) 场景切换点优先
    for ts in sorted(scene_times or []):
        if ts < start or ts > end:
            continue
        if all(abs(ts - p) >= gap for p in picked):
            picked.append(round(ts, 2))
        if len(picked) >= budget:
            break

    # 2) 均匀点补齐：从密集网格里每次挑「离已选点最远」的那个，
    #    保证覆盖整片，而不是被场景点挤在前半段
    if len(picked) < budget:
        grid_size = max(48, budget * 8)
        grid = [start + span * (i + 0.5) / grid_size for i in range(grid_size)]
        while len(picked) < budget:
            best = None
            best_dist = -1.0
            for ts in grid:
                dist = min((abs(ts - p) for p in picked), default=float("inf"))
                if dist > best_dist and dist >= gap * 0.5:
                    best, best_dist = ts, dist
            if best is None:
                break
            picked.append(round(best, 2))

    # 3) 只看了前一小段时，在实际看过的地方再补 1-2 个点
    if 0 < watched_seconds < duration * 0.9 and len(picked) < budget:
        for ratio in (0.4, 0.8):
            ts = watched_seconds * ratio
            if start <= ts <= end and all(abs(ts - p) >= gap for p in picked):
                picked.append(round(ts, 2))

    if not picked:
        picked = [round(start + span / 2, 2)]

    return sorted(picked)[:budget]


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


def _elapsed(started: float) -> str:
    return f"耗时 {time.monotonic() - started:.2f} 秒"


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
    batches = (len(ordered) + batch_size - 1) // batch_size
    calls = failures = empty = unreadable = 0
    started = time.monotonic()
    for i in range(0, len(ordered), batch_size):
        batch = ordered[i: i + batch_size]
        label_batch = f"第 {i // batch_size + 1}/{batches} 批"
        batch_started = time.monotonic()
        lines = []
        images = []
        sent = {}
        for ts, path in batch:
            try:
                images.append(_data_url(path, settings.frame_long_edge))
            except OSError:
                unreadable += 1
                continue
            label = mmss(ts)
            sent[label] = ts
            lines.append(f"- 时间点 {label}｜字幕：{align_transcript(transcript, ts) or '（无字幕）'}")
        if not images:
            _visual_log(f"{label_batch} 全部 {len(batch)} 帧读取失败，跳过调用，{_elapsed(batch_started)}", "WARN")
            continue
        prompt = FRAME_PROMPT.format(title=title, up=up_name, duration=mmss(duration))
        prompt += "\n\n本次时间点与对应字幕：\n" + "\n".join(lines)
        calls += 1
        _visual_log(f"{label_batch} 开始调用视觉模型，送入 {len(images)}/{len(batch)} 帧")
        try:
            data, response = await llm.chat_json(
                [
                    {"role": "system", "content": "你是严谨的视频内容分析助手，只依据给定画面和字幕作答。"},
                    image_message(prompt, images),
                ],
                model=llm.settings.vision_model,
                temperature=0.2,
                max_tokens=1600,
            )
        except ProviderStop:
            raise
        except Exception as exc:
            failures += 1
            reason = "模型异常" if isinstance(exc, LLMError) else safe_error(exc)
            _visual_log(f"{label_batch} 调用失败（{reason}），用量未知，{_elapsed(batch_started)}", "WARN")
            continue
        before = len(notes)
        segments = data.get("segments") if isinstance(data, dict) else None
        used = set()
        for index, seg in enumerate(segments if isinstance(segments, list) else []):
            if not isinstance(seg, dict) or not any(
                isinstance(seg.get(k), str) and seg[k].strip() for k in ("visual", "says", "extra")
            ):
                continue
            ts_label = str(seg.get("ts") or "").strip()
            if ts_label:
                seconds = _label_to_sec(ts_label, -1)
                if seconds < 0:
                    continue
                ts_label = mmss(seconds)
            elif index < len(sent):
                ts_label = list(sent)[index]
            if ts_label not in sent or ts_label in used:
                continue
            used.add(ts_label)
            notes.append(FrameNote(
                ts=sent[ts_label],
                label=ts_label,
                visual=str(seg.get("visual") or "")[:200],
                says=str(seg.get("says") or "")[:200],
                extra=str(seg.get("extra") or "")[:300],
            ))
        if isinstance(data, dict):
            for ad in data["ads"] if isinstance(data.get("ads"), list) else []:
                if isinstance(ad, dict):
                    ads.append({"ts": str(ad.get("ts") or ""), "why": str(ad.get("why") or "")[:200]})
            overall = overall or str(data.get("overall_visual") or "")
        added = len(notes) - before
        if not added:
            empty += 1
        usage = getattr(response, "usage", None)
        cost = (f"输入 {count(usage.prompt_tokens)} / 输出 {count(usage.completion_tokens)} tokens"
                if usage is not None else "用量未知")
        _visual_log(f"{label_batch} 返回有效描述 {added} 条，{cost}，{_elapsed(batch_started)}",
                    "INFO" if added else "WARN")

    all_failed = calls > 0 and calls == failures
    outcome = ("视觉模型调用全部失败" if all_failed else "未获得有效描述" if not notes else
               "视觉分析部分失败" if failures or empty or unreadable else "视觉分析完成")
    _visual_log(
        f"{outcome}，共 {batches} 批，调用 {calls} 批，失败 {failures} 批，无有效描述 {empty} 批，"
        f"读取失败 {unreadable} 帧，保留 {len(notes)} 条描述、{len(ads)} 条广告提示，{_elapsed(started)}",
        "ERROR" if all_failed else "WARN" if not notes or failures or empty or unreadable else "INFO",
    )
    if all_failed:
        raise LLMError("视觉模型调用全部失败", safe="视觉模型调用全部失败，本条改用字幕或统计总结")

    return VisualResult(
        frames=sorted(notes, key=lambda note: note.ts), ads=ads, overall=overall, model=llm.settings.vision_model,
        skipped_reason="" if notes else "多模态调用未返回有效结果",
    )


def _label_to_sec(label: str, fallback: float) -> float:
    try:
        mm, ss = label.split(":")
        if not mm.isdecimal() or not ss.isdecimal() or int(ss) >= 60:
            return fallback
        return float(int(mm) * 60 + int(ss))
    except (ValueError, AttributeError, OverflowError):
        return fallback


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
    """Compatibility entry point for existing callers."""
    return await analyze_media_frames(llm=llm, settings=settings, media_key=bvid,
                                      title=title, up_name=up_name, duration=duration,
                                      transcript=transcript, watched_seconds=watched_seconds,
                                      frame_fetcher=frame_fetcher, out_dir=out_dir)


async def analyze_media_frames(
    *, llm: LLMClient | None, settings: VisionSettings, media_key: str,
    title: str, up_name: str, duration: int, transcript: Transcript | TextEvidence,
    watched_seconds: int, frame_fetcher: FrameFetcher | None, out_dir: Path,
) -> VisualResult:
    if not settings.enabled:
        return VisualResult(skipped_reason="视觉通道已关闭")
    if llm is None or not llm.has_vision:
        _visual_log("未配置多模态模型，跳过画面采样", "WARN")
        return VisualResult(skipped_reason="未配置多模态模型")
    if frame_fetcher is None:
        _visual_log("未配置视频来源，跳过画面采样", "WARN")
        return VisualResult(skipped_reason="未配置本地视频来源，画面采样已跳过")
    reason_for_unavailable = getattr(frame_fetcher, "unavailable_reason", None)
    if callable(reason_for_unavailable):
        blocked = reason_for_unavailable()
        if blocked:
            _visual_log("取帧来源不可用，跳过画面采样", "WARN")
            return VisualResult(skipped_reason=blocked)
    # 把 frame_long_edge 注入取帧器：ffmpeg 直接产出接近目标尺寸的帧，
    # 避免高分辨率视频抽帧又解码再缩放的浪费（送模型前仍会按配置兜底缩放）。
    if hasattr(frame_fetcher, "frame_long_edge"):
        try:
            frame_fetcher.frame_long_edge = settings.frame_long_edge  # type: ignore[attr-defined]
        except Exception:
            pass
    scene_times: list[float] | None = None
    started = time.monotonic()
    _visual_log(f"开始画面采样，视频时长 {count(duration)} 秒，设置上限 {count(settings.max_frames)} 帧")
    sample = getattr(frame_fetcher, 'sample_previews', None)
    if callable(sample):
        try:
            frames = await sample(media_key, settings, out_dir, duration=duration,
                                  has_text=bool(transcript.text.strip()) and transcript.source not in ('none', 'text'),
                                  coverage=transcript.coverage)
        except ProviderStop:
            raise
        except Exception as exc:
            _visual_log(f"取帧异常（{safe_error(exc)}），改用文本总结，{_elapsed(started)}", "WARN")
            return VisualResult(skipped_reason="取帧异常")
        if not frames:
            return VisualResult(skipped_reason="未获得可用预览图")
        _visual_log(f"取帧完成，获得 {len(frames)} 帧，{_elapsed(started)}")
        return await analyze_frames(llm=llm, settings=settings, title=title, up_name=up_name,
                                    duration=duration, transcript=transcript, frame_paths=frames)
    if settings.scene_detect and hasattr(frame_fetcher, "scenes"):
        try:
            scene_times = await frame_fetcher.scenes(media_key)  # type: ignore[attr-defined]
        except ProviderStop:
            raise
        except Exception as exc:
            _visual_log(f"场景检测失败（{safe_error(exc)}），改用均匀采样", "WARN")
            scene_times = None
    points = plan_timestamps(
        duration, settings, watched_seconds=watched_seconds, scene_times=scene_times
    )
    _visual_log(f"检测到 {len(scene_times or [])} 个场景切换点，计划取帧 {len(points)} 张，{_elapsed(started)}")
    fetch_started = time.monotonic()
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        frames = await frame_fetcher.fetch(media_key, points, out_dir)
    except ProviderStop:
        raise
    except Exception as exc:
        _visual_log(f"取帧异常（{safe_error(exc)}），改用文本总结，{_elapsed(fetch_started)}", "WARN")
        return VisualResult(skipped_reason="取帧异常")
    _visual_log(f"取帧{'完成' if frames else '失败'}，获得 {len(frames)}/{len(points)} 帧，"
                f"缺失 {max(0, len(points) - len(frames))} 帧，{_elapsed(fetch_started)}",
                "INFO" if frames and len(frames) == len(points) else "WARN")
    if not frames:
        return VisualResult(skipped_reason="取帧失败，未获得画面")
    return await analyze_frames(
        llm=llm, settings=settings, title=title, up_name=up_name, duration=duration,
        transcript=transcript, frame_paths=frames,
    )
