"""正文获取：字幕优先，缺失时转写。

正文质量直接决定总结质量。这里按 ``transcript.prefer`` 的顺序尝试：

1. ``cc``   —— 登录态下取到的 CC / AI 字幕轨（最省，质量稳定）
2. ``ai``   —— 同上（B站 AI 字幕），与 cc 区分只为便于统计来源
3. ``asr``  —— 没有字幕时转写音频：本地 faster-whisper 或云端 ASR

拿不到正文时**不编造**：返回 ``None``，由上游把该视频降级为
“简介 + 标签 + 弹幕热度 + 可选画面采样”的浅层总结，并在日报里明确标注正文缺失。

外部命令调用约定（审查 P0 / P2）
--------------------------------
* 一律走 ``create_subprocess_exec``（或同步的列表式 ``subprocess`` 调用），
  **不使用 shell**：命令字符串先用 :func:`shlex.split` 拆成参数列表，路径里有空格
  也不会被拆断，也不存在命令注入面。
* 来自外部的 ``bvid`` 必须先用 :data:`BVID_PATTERN` 校验，非法即抛
  :class:`TranscriptError`——它既会拼进命令行，也会拼进临时文件名。
* 可能挂起的外部调用统一加 :func:`asyncio.wait_for` 超时，超时后 **kill + 收尸**，
  不留僵尸进程。
* 临时目录/切片用 ``TemporaryDirectory`` 或 ``try/finally`` 管理，
  成功、失败、超时等所有出口都会清理。
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence, TYPE_CHECKING

import httpx

from ..config import ASRSettings, Config
from ..core.quality import language_code, min_chars, timeline_mismatch
from ..core.media import ProviderStop

if TYPE_CHECKING:
    from ..fetch.bilibili import BilibiliClient

#: 全站视频号格式。bvid 来自外部（B站接口/Web 面板/URL 参数），会拼进命令行与
#: 临时文件名，所以必须先校验再用。
BVID_PATTERN = re.compile(r"^BV[0-9A-Za-z]+$")

#: 外部命令的默认超时（秒），可用环境变量覆盖（见 :func:`_env_seconds`）。
DEFAULT_MEDIA_TIMEOUT_SEC = 60.0
MEDIA_TIMEOUT_ENV = "GAZE_MEDIA_TIMEOUT_SEC"

#: 清理进程时最多等多久（秒），避免 kill 之后再卡住。
_KILL_GRACE_SEC = 5.0
#: 收尸后残留输出的保留上限，避免大日志一直挂在内存里。
_STDERR_TAIL = 400


class TranscriptError(RuntimeError):
    pass


# ---------------------------------------------------------------------------------- 进程与路径工具
def is_valid_bvid(bvid: Any) -> bool:
    """判断一个外部来源的 bvid 是否合法。"""
    return isinstance(bvid, str) and bool(BVID_PATTERN.match(bvid))


def require_bvid(bvid: Any, error_cls: type[Exception] = TranscriptError) -> str:
    """校验 bvid，非法时抛明确错误（带上错误类型和数据，便于排查）。"""
    if not isinstance(bvid, str):
        raise error_cls(f"非法 bvid：需要字符串，实际是 {type(bvid).__name__}")
    if not BVID_PATTERN.match(bvid):
        raise error_cls(f"非法 bvid：{bvid!r}（要求匹配 {BVID_PATTERN.pattern}）")
    return bvid


def _env_seconds(name: str, default: float) -> float:
    """读取“秒”类环境变量；非法值退回默认，不让脏配置把超时变成 0/负数。"""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def _strip_matching_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ("'", '"'):
        return token[1:-1]
    return token


def split_command(template: str) -> list[str]:
    """把命令字符串拆成 argv 列表（交给 ``create_subprocess_exec``，不走 shell）。

    - POSIX：标准 ``shlex.split`` 规则。
    - Windows：用 ``posix=False`` 拆分以**保留反斜杠路径**，再剥掉外层引号。
      因此命令模板里含空格的路径请用双引号包起来，例如::

          '"C:/Program Files/tool.exe" --out "{out}"'

    Windows 上直接 ``posix=True`` 会把 ``C:\\Users`` 里的反斜杠吃掉，导致路径损坏。
    """
    if os.name == "nt":
        return [_strip_matching_quotes(tok) for tok in shlex.split(template, posix=False)]
    return shlex.split(template, posix=True)


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    """结束子进程并**等待其真正退出**（不 kill 只 exit 会留僵尸）。"""
    if proc.returncode is not None:
        return
    try:
        proc.kill()
    except ProcessLookupError:      # 已经自己退了
        pass
    except OSError:
        pass
    try:
        await asyncio.wait_for(asyncio.shield(proc.wait()), timeout=_KILL_GRACE_SEC)
    except (asyncio.TimeoutError, ProcessLookupError, OSError):
        pass


def _stderr_tail(err: bytes | None, limit: int = _STDERR_TAIL) -> str:
    if not err:
        return ""
    text = err.decode("utf-8", "replace").strip()
    return text[-limit:]


async def _run_command(
    argv: Sequence[str],
    *,
    timeout: float | None,
    error_cls: type[Exception],
    what: str,
) -> tuple[int, bytes]:
    """跑一个外部命令（**exec 语义，不经过 shell**），带超时与失败清理。

    返回 ``(returncode, stderr 原始字节)``。超时抛 ``error_cls``，不会留下运行的子进程。
    调用方按需自行截取/解码 stderr（场景检测要完整 stderr，报错信息只留尾部）。
    """
    args = [str(a) for a in argv]
    if not args:
        raise error_cls(f"{what}：命令为空")
    # 位置参数让 monkeypatch 的调用方向后兼容，关键字只给管道
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        await _terminate_process(proc)
        try:   # 读完残留并回收管道，避免子进程因管道未关闭而卡住
            await asyncio.wait_for(proc.communicate(), timeout=_KILL_GRACE_SEC)
        except (asyncio.TimeoutError, OSError, ValueError):
            pass
        raise error_cls(f"{what}：超时（{timeout}s）") from None
    except asyncio.CancelledError:
        await _terminate_process(proc)
        raise
    return (proc.returncode if proc.returncode is not None else -1), (err or b"")


async def _run_command_safely(
    argv: Sequence[str],
    *,
    timeout: float | None,
    what: str,
) -> tuple[int, bytes]:
    """同 :func:`_run_command`，但启动失败只当作“不可用”，返回 (-1, 说明)。"""
    try:
        return await _run_command(argv, timeout=timeout, error_cls=TranscriptError, what=what)
    except TranscriptError:
        raise
    except OSError as exc:
        return -1, f"{what}：无法启动（{exc}）".encode("utf-8")


def _mmss(seconds: float) -> str:
    total = max(0, int(seconds))
    return f"{total // 60:02d}:{total % 60:02d}"


@dataclass
class Transcript:
    bvid: str
    source: str            # cc / ai / asr-local / asr-cloud / text / none
    text: str
    segments: list[dict[str, Any]] = field(default_factory=list)
    coverage: float = 0.0
    language: str = ""
    notes: str = ""
    duration: int = 0

    @property
    def chars(self) -> int:
        return len(self.text)

    @property
    def usable(self) -> bool:
        return self.chars >= min_chars(self.duration)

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
        require_bvid(bvid)
        prefer = self.config.prefer_sources or ["cc", "ai", "asr"]
        sub_error = ""

        if "cc" in prefer or "ai" in prefer:
            try:
                if hasattr(bili, "fetch_subtitles_with_note"):
                    sub, sub_error = await bili.fetch_subtitles_with_note(
                        bvid, aid=aid, cid=cid, title=title, tags=tags or [], duration=duration
                    )
                else:
                    sub = await bili.fetch_subtitles(
                        bvid, aid=aid, cid=cid, title=title, tags=tags or []
                    )
                    sub_error = getattr(bili, "last_subtitle_note", "") or ""
            except ProviderStop:
                raise
            except Exception:  # 字幕失败不应中断整条流水线
                sub = None
                sub_error = '平台字幕获取失败'
            if sub and (reason := timeline_mismatch(sub.segments, duration)):
                sub_error = reason
                sub = None
            if sub and sub.chars >= min_chars(duration):
                return Transcript(
                    bvid=bvid, source=sub.source, text=sub.text,
                    segments=sub.segments, coverage=sub.coverage,
                    language=sub.language, notes=sub.notes, duration=duration,
                )
            if sub and sub.chars:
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
            except ProviderStop:
                raise
            except Exception:
                return Transcript(
                    bvid=bvid, source="none", text="",
                    notes=f"音频获取失败；{sub_error}".strip("；"),
                )
            try:
                text, segments = await self.transcribe(audio_path)
            except ProviderStop:
                raise
            except Exception:
                return Transcript(bvid=bvid, source='none', text='', notes='已有转写服务不可用')
            finally:
                _safe_unlink(audio_path)
                if audio_path.parent.name.startswith("gaze-audio-"):
                    shutil.rmtree(audio_path.parent, ignore_errors=True)
            if text:
                return Transcript(
                    bvid=bvid, source=f"asr-{self.asr.backend}", text=text,
                    segments=segments, coverage=_segments_coverage(segments, duration),
                    language=language_code(segments[0].pop('language', None)) if segments else '',
                    duration=duration, notes=f"字幕缺失({sub_error or '无'})，已转写",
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
        str(audio_path), beam_size=1,
    )
    segments: list[dict[str, Any]] = []
    texts: list[str] = []
    for seg in segments_iter:
        text = (seg.text or "").strip()
        if not text:
            continue
        segments.append({"start": round(seg.start, 3), "end": round(seg.end, 3), "text": text})
        texts.append(text)
    if segments:
        segments[0]['language'] = getattr(info, 'language', '')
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
    # 切片目录由 split_audio_for_cloud 管理：正常返回、抛错、被取消都会清掉
    with tempfile.TemporaryDirectory(prefix="gaze-asr-") as scratch:
        chunk_paths = await split_audio_for_cloud(audio_path, settings.cloud_chunk_sec,
                                                  Path(scratch))
        async with httpx.AsyncClient(timeout=600.0) as client:
            for chunk_path in chunk_paths:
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
    return " ".join(p for p in text_parts if p), []


async def split_audio_for_cloud(
    audio_path: Path,
    chunk_sec: int,
    out_dir: Path,
    *,
    timeout: float | None = None,
) -> list[Path]:
    """用 ffmpeg segment 把音频切成不超过 ``chunk_sec`` 的片段。

    切片全部写在调用方给的 ``out_dir`` 里（由调用方的 ``TemporaryDirectory``
    兜底清理）：**这里不自己创建目录**，也就不会在异常路径上留下垃圾。
    ffmpeg 缺失、超时或报错时退化为整段上传（行为与原实现一致）。
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return [audio_path]
    if timeout is None:
        timeout = _env_seconds(MEDIA_TIMEOUT_ENV, DEFAULT_MEDIA_TIMEOUT_SEC)
    out_dir.mkdir(parents=True, exist_ok=True)
    pattern = str(out_dir / "chunk_%03d.mp3")
    # 列表参数 + exec：路径含空格/中文也不会被拆开，也没有 shell 注入面
    argv = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(audio_path), "-f", "segment", "-segment_time", str(chunk_sec),
        "-acodec", "libmp3lame", "-ar", "16000", "-ac", "1", pattern,
    ]
    try:
        code, _err = await _run_command(
            argv, timeout=timeout, error_cls=TranscriptError, what="音频切片",
        )
    except (TranscriptError, OSError):
        return [audio_path]
    if code != 0:
        return [audio_path]
    chunks = sorted(out_dir.glob("chunk_*.mp3"))
    return chunks or [audio_path]


async def _split_audio(
    audio_path: Path, chunk_sec: int, *, timeout: float | None = None
) -> list[Path]:
    """兼容旧调用：自己开一个临时目录切片，用完即删。

    **不要**在需要逐个上传的场景用它——临时目录在返回时就清掉了，切片也会一起消失。
    云端转写请用 :func:`_transcribe_cloud` 内部那套 ``TemporaryDirectory`` 用法。
    """
    with tempfile.TemporaryDirectory(prefix="gaze-asr-") as scratch:
        return await split_audio_for_cloud(audio_path, chunk_sec, Path(scratch), timeout=timeout)


# ------------------------------------------------------------------ 音频获取
class AudioFetcher:
    """把视频音频下载到本地临时文件。

    这里刻意**不内置播放地址解析**：B站的播放地址需要额外的鉴权流程，
    且随会员/版权状态变化。默认实现交给用户可插拔的可执行命令，
    项目自身的默认路径是“字幕优先 + 采样理解”，不依赖音视频下载。

    命令字符串按 shell 规则用 :func:`shlex.split` 拆成参数列表后 **exec** 执行
    （不经 shell）；占位符 ``{bvid}`` / ``{out}`` / ``{aid}`` / ``{cid}`` 在拆分之前替换，
    含空格的输出路径会作为单个参数原样传给子进程。
    """

    def __init__(self, command: str | None = None, *, timeout: float | None = None):
        self.command = command or os.environ.get("GAZE_AUDIO_CMD", "")
        self.timeout = (
            timeout if timeout is not None
            else _env_seconds(MEDIA_TIMEOUT_ENV, DEFAULT_MEDIA_TIMEOUT_SEC)
        )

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
        # bvid 来自外部接口：先校验再拼命令行/文件名
        bvid = require_bvid(bvid)
        out_dir = Path(tempfile.mkdtemp(prefix=f"gaze-audio-{bvid}-"))
        out = out_dir / f"{bvid}.mp3"
        try:
            template = self.command.format(bvid=bvid, out=str(out),
                                           aid=aid or "", cid=cid or "")
            try:
                argv = split_command(template)
            except ValueError as exc:
                raise TranscriptError(f"音频获取命令无法解析：{exc}") from exc
            if not argv:
                raise TranscriptError("音频获取命令为空")
            code, err = await _run_command(
                argv, timeout=self.timeout, error_cls=TranscriptError,
                what="音频获取命令",
            )
            if code != 0:
                detail = f"：{_stderr_tail(err)}" if err else ""
                raise TranscriptError(f"音频获取命令失败（退出码 {code}）{detail}")
            if not out.exists() or out.stat().st_size <= 0:
                raise TranscriptError("音频获取命令未产出文件")
        except BaseException:
            # 成功、失败、超时、取消都在这里收尾：不留下临时目录
            shutil.rmtree(out_dir, ignore_errors=True)
            raise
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
