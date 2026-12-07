"""正文获取：字幕优先，缺失时转写。

正文质量直接决定总结质量。这里按 ``transcript.prefer`` 的顺序尝试：

1. ``cc``   —— 登录态下取到的 CC / AI 字幕轨（最省，质量稳定）
2. ``ai``   —— 同上（B站 AI 字幕），与 cc 区分只为便于统计来源
3. ``asr``  —— 没有字幕时转写音频：本地 faster-whisper 或云端 ASR

拿不到正文时**不编造**：返回 ``None``，由上游把该视频降级为
“简介 + 标签 + 弹幕热度 + 可选画面采样”的浅层总结，并在日报里明确标注正文缺失。
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Awaitable

import httpx

from ..config import ASRSettings, Config
from ..fetch.bilibili import BilibiliClient


class TranscriptError(RuntimeError):
    pass


@dataclass
class Transcript:
    bvid: str
    source: str            # cc / ai / asr-local / asr-cloud / text / none
    text: str
    segments: list[dict[str, Any]] = field(default_factory=list)
    coverage: float = 0.0
    language: str = ""
    notes: str = ""

    @property
    def chars(self) -> int:
        return len(self.text)

    @property
    def usable(self) -> bool:
        return self.chars >= 80

    def timeline(self, *, every: int = 60) -> str:
        """把字幕压成“时间点: 文本”的粗时间轴，给视觉采样做对齐用。"""
        if not self.segments:
            return ""
        lines: list[str] = []
        bucket_start = -1
        buf: list[str] = []
        for seg in self.segments:
            slot = int(seg["start"] // every)
            if slot != bucket_start:
                if buf:
                    lines.append(f"[{_mmss(bucket_start * every)}] {' '.join(buf)[:200]}")
                bucket_start = slot
                buf = [seg["text"]]
            else:
                buf.append(seg["text"])
        if buf:
            lines.append(f"[{_mmss(bucket_start * every)}] {' '.join(buf)[:200]}")
        return "\n".join(lines)


def _mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


class TranscriptService:
    def __init__(self, config: Config):
        self.config = config
        self.asr = config.asr

    async def obtain(
        self,
        bili: BilibiliClient,
        bvid: str,
        *,
        duration: int = 0,
        aid: int | None = None,
        cid: int | None = None,
        title: str = "",
        tags: list[str] | None = None,
        audio_fetcher: "AudioFetcher | None" = None,
    ) -> Transcript:
        prefer = self.config.prefer_sources or ["cc", "ai", "asr"]
        sub_error = ""

        if "cc" in prefer or "ai" in prefer:
            try:
                sub = await bili.fetch_subtitles(
                    bvid, aid=aid, cid=cid, title=title, tags=tags or []
                )
            except Exception as exc:  # 字幕失败不应中断整条流水线
                sub = None
                sub_error = str(exc)
            else:
                # 字幕层可能因“错轨/不稳定”主动丢弃，原因记录在客户端上
                sub_error = getattr(bili, "last_subtitle_note", "") or ""
            if sub and sub.chars >= 80:
                return Transcript(
                    bvid=bvid, source=sub.source, text=sub.text,
                    segments=sub.segments, coverage=sub.coverage,
                    language=sub.language, notes=sub.notes,
                )
            if sub and 0 < sub.chars < 80:
                # 极短字幕（如只有片头字幕）不足以总结，仍尝试转写
                sub_error = f"字幕过短({sub.chars}字)"

        if "asr" in prefer and duration and duration <= self.asr.max_duration_sec:
            if audio_fetcher is None:
                return Transcript(
                    bvid=bvid, source="none", text="",
                    notes=f"无可用字幕；未配置音频获取器（{sub_error or '无字幕'}）",
                )
            try:
                audio_path = await audio_fetcher.fetch(bvid, aid=aid, cid=cid, duration=duration)
            except Exception as exc:
                return Transcript(
                    bvid=bvid, source="none", text="",
                    notes=f"音频获取失败：{exc}；{sub_error}".strip("；"),
                )
            try:
                text, segments = await self.transcribe(audio_path)
            finally:
                _safe_unlink(audio_path)
            if text:
                return Transcript(
                    bvid=bvid, source=f"asr-{self.asr.backend}", text=text,
                    segments=segments, coverage=_segments_coverage(segments, duration),
                    language="zh", notes=f"字幕缺失({sub_error or '无'})，已转写",
                )
            return Transcript(bvid=bvid, source="none", text="",
                              notes=f"转写为空；{sub_error}".strip("；"))

        return Transcript(
            bvid=bvid, source="none", text="",
            notes=f"无字幕且未启用转写（时长 {duration}s）；{sub_error}".strip("；"),
        )

    # ------------------------------------------------------------------ ASR
    async def transcribe(
        self, audio_path: Path
    ) -> tuple[str, list[dict[str, Any]]]:
        if self.asr.backend == "cloud":
            return await _transcribe_cloud(audio_path, self.asr)
        return await asyncio.to_thread(_transcribe_local, audio_path, self.asr)


# --------------------------------------------------------------- 本地 whisper
def _transcribe_local(audio_path: Path, settings: ASRSettings) -> tuple[str, list[dict[str, Any]]]:
    try:
        from faster_whisper import WhisperModel  # type: ignore
    except ModuleNotFoundError as exc:  # pragma: no cover - 取决于环境
        raise TranscriptError(
            "未安装 faster-whisper：pip install 'gaze[asr]'，"
            "或把 [transcript.asr] backend 改成 \"cloud\""
        ) from exc

    device = settings.device
    if device == "auto":
        device = "cuda" if _cuda_available() else "cpu"
    model = WhisperModel(settings.local_model, device=device, compute_type=settings.compute_type)
    segments_iter, info = model.transcribe(
        str(audio_path), language="zh", vad_filter=True, beam_size=1,
    )
    segments: list[dict[str, Any]] = []
    texts: list[str] = []
    for seg in segments_iter:
        text = (seg.text or "").strip()
        if not text:
            continue
        segments.append({"start": round(seg.start, 3), "end": round(seg.end, 3), "text": text})
        texts.append(text)
    return " ".join(texts), segments


def _cuda_available() -> bool:
    try:
        import torch  # type: ignore
        return bool(torch.cuda.is_available())
    except Exception:
        return False


# --------------------------------------------------------------- 云端 whisper
async def _transcribe_cloud(audio_path: Path, settings: ASRSettings) -> tuple[str, list[dict[str, Any]]]:
    key = settings.cloud_key
    if not key:
        raise TranscriptError(
            f"云端 ASR 缺少 API Key：请设置环境变量 {settings.cloud_key_env}"
        )
    text_parts: list[str] = []
    async with httpx.AsyncClient(timeout=600.0) as client:
        for chunk_path in _split_audio(audio_path, settings.cloud_chunk_sec):
            with chunk_path.open("rb") as fh:
                files = {"file": (chunk_path.name, fh, "audio/mpeg")}
                data = {"model": settings.cloud_model, "response_format": "json"}
                resp = await client.post(
                    f"{settings.cloud_base_url}/audio/transcriptions",
                    headers={"Authorization": f"Bearer {key}"},
                    files=files, data=data,
                )
            if resp.status_code >= 400:
                raise TranscriptError(
                    f"云端 ASR 失败 HTTP {resp.status_code}: {resp.text[:300]}"
                )
            payload = resp.json()
            text_parts.append(str(payload.get("text") or "").strip())
            if chunk_path != audio_path:
                _safe_unlink(chunk_path)
    return " ".join(p for p in text_parts if p), []


def _split_audio(audio_path: Path, chunk_sec: int) -> list[Path]:
    """按固定时长切片（ffmpeg segment）；无 ffmpeg 时整段上传。"""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return [audio_path]
    out_dir = Path(tempfile.mkdtemp(prefix="gaze-asr-"))
    pattern = str(out_dir / "chunk_%03d.mp3")
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(audio_path), "-f", "segment", "-segment_time", str(chunk_sec),
        "-acodec", "libmp3lame", "-ar", "16000", "-ac", "1", pattern,
    ]
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode != 0:
        return [audio_path]
    chunks = sorted(out_dir.glob("chunk_*.mp3"))
    return chunks or [audio_path]


# ------------------------------------------------------------------ 音频获取
class AudioFetcher:
    """把视频音频下载到本地临时文件。

    这里刻意**不内置播放地址解析**：B站的播放地址需要额外的鉴权流程，
    且随会员/版权状态变化。默认实现交给用户可插拔的可执行命令，
    项目自身的默认路径是“字幕优先 + 采样理解”，不依赖音视频下载。
    """

    def __init__(self, command: str | None = None, *, timeout: float = 900.0):
        self.command = command or os.environ.get("GAZE_AUDIO_CMD", "")
        self.timeout = timeout

    @property
    def available(self) -> bool:
        return bool(self.command)

    async def fetch(self, bvid: str, *, aid: int | None = None,
                    cid: int | None = None, duration: int = 0) -> Path:
        if not self.command:
            raise TranscriptError(
                "未配置音频获取命令。保留完整内容依赖拥有授权的内容获取方式；"
                "本项目默认走“字幕 + 关键帧采样”，不内置音视频下载。"
                "如你有合法来源，可设置 GAZE_AUDIO_CMD（支持 {bvid} {out} 占位符）。"
            )
        out_dir = Path(tempfile.mkdtemp(prefix=f"gaze-audio-{bvid}-"))
        out = out_dir / f"{bvid}.mp3"
        cmd = self.command.format(bvid=bvid, out=str(out), aid=aid or "", cid=cid or "")
        proc = await asyncio.create_subprocess_shell(
            cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
        )
        try:
            await asyncio.wait_for(proc.communicate(), timeout=self.timeout)
        except asyncio.TimeoutError as exc:
            proc.kill()
            raise TranscriptError("音频获取超时") from exc
        if not out.exists():
            raise TranscriptError("音频获取命令未产出文件")
        return out


def _segments_coverage(segments: list[dict[str, Any]], duration: int) -> float:
    if not segments or duration <= 0:
        return 0.0
    covered = sum(max(0.0, seg["end"] - seg["start"]) for seg in segments)
    return round(min(1.0, covered / duration), 4)


def _safe_unlink(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
