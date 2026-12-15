"""编排层：把“抓取 → 正文 → 采样 → 单条总结 → 当日汇总 → 渲染”串起来。

关键工程约束
------------
* **幂等 + 断点续跑**：``ingest`` 只抓历史；``process_day`` 对已完成的视频跳过，
  中断后重跑只补未完成部分。对同一日期重复执行本工具是安全的。
* **单条失败不影响整体**：任一视频在转写/采样/总结环节抛错，都只会把该条标成
  ``failed`` 并记录原因，日报仍会生成，并在附录里列出失败条目。
* **预算可控**：单条处理并发度由 ``bilibili.max_concurrency`` 配置（不再写死 2），
  长视频限制分块数；每轮结束打印 token 用量，便于核对成本。
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Sequence
from zoneinfo import ZoneInfo

import httpx

from .config import Config
from .digest.analyzer import (
    OVERVIEW_PROMPT,
    OVERVIEW_SYSTEM,
    DailyAnalyzer,
    build_items_payload,
    compute_stats,
)
from .fetch.bilibili import (
    BilibiliClient,
    BilibiliError,
    RiskControlError,
    date_window,
    history_item_to_event,
)
from .llm.client import LLMClient, LLMError
from .progress import ProgressEvent, count, current_item, progress_stage, safe_error
from .render.report import build_bundle, save_report
from .store import Store, WatchEvent
from .summarize.video import VideoResult, VideoSummarizer
from . import vocab as vocab_mod
from .tagging import resolve_taxonomy_data, tag_payload, tag_video
from .transcript.pipeline import AudioFetcher, Transcript, TranscriptService
from .vision.sampler import FFmpegFrameFetcher, FrameFetcher, VisualResult, run_visual_stage
from .vision.snapshot import BilibiliSnapshotFetcher


# 在日报的 stats_json 中附带缓存私有数据，不改库表，也不放入导出统计。
_DAILY_CACHE_KEY = "_analysis_cache"

# 提示词本身也是分析输入：改了提示词就该重新分析。
_DIGEST_PROMPT_FINGERPRINT = hashlib.sha256(
    "\x00".join([OVERVIEW_SYSTEM, OVERVIEW_PROMPT]).encode("utf-8")
).hexdigest()


def _daily_analysis_fingerprint(
    *,
    date: str,
    stats: dict[str, Any],
    items: Sequence[dict[str, Any]],
    config: Config,
) -> str:
    """把“会影响当日分析结论的输入”压成一个稳定指纹。

    只有统计、喂给模型的明细、模型/提示词设置都没变时，
    才允许复用缓存的分析正文；任意一项变了都要重算，
    否则会出现「数据或模型变了，日报结论还是旧的」。
    """
    payload = {
        "version": 1,
        "date": date,
        "stats": stats,
        "items": list(items),
        "llm": {
            "base_url": config.llm.base_url,
            "digest_model": config.llm.digest_model,
            "temperature": config.llm.temperature,
        },
        "digest": {
            "merge_repeats": config.digest.merge_repeats,
        },
        "prompt": _DIGEST_PROMPT_FINGERPRINT,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _daily_cache_metadata(cached: dict[str, Any] | None) -> dict[str, Any]:
    stats = (cached or {}).get("stats")
    metadata = stats.get(_DAILY_CACHE_KEY) if isinstance(stats, dict) else None
    return metadata if isinstance(metadata, dict) else {}


@dataclass
class RunSummary:
    date: str
    ingested: int = 0
    processed: int = 0
    skipped: int = 0
    failed: list[dict[str, str]] = field(default_factory=list)
    weak_evidence: int = 0
    written: dict[str, str] = field(default_factory=dict)
    token_usage: dict[str, int] = field(default_factory=dict)
    stopped_by_risk: bool = False
    cancelled: bool = False
    circuit_broken: str = ""
    degraded: int = 0
    watched: int = 0


def _is_fatal_llm_error(message: str) -> bool:
    text = str(message or "")
    return any(
        tok in text
        for tok in ("HTTP 401", "HTTP 402", "HTTP 403", "未配置 API Key", "单日 token 预算上限",
                    "上游模型服务暂时不可用")
    )


class DigestService:
    def __init__(
        self,
        config: Config,
        *,
        store: Store | None = None,
        bili: BilibiliClient | None = None,
        llm: LLMClient | None = None,
        frame_fetcher: FrameFetcher | None = None,
        audio_fetcher: AudioFetcher | None = None,
        progress: Callable[[str], None] | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ):
        self.config = config
        self.tz = ZoneInfo(config.timezone)
        self.store = store or Store(config.db_path)
        self.bili = bili
        self._llm = llm
        if frame_fetcher is not None:
            self.frame_fetcher = frame_fetcher
        elif config.vision.video_dir or config.vision.video_cmd:
            # 高级用法：用户自己准备了视频，走 ffmpeg 精确抽帧
            self.frame_fetcher = FFmpegFrameFetcher(
                video_dir=config.vision.video_dir or None,
                video_cmd=config.vision.video_cmd or None,
                ffmpeg=config.vision.ffmpeg or None,
            )
        else:
            # 默认：官方预览图（不下载视频，装完即用）
            self.frame_fetcher = BilibiliSnapshotFetcher(
                config.bilibili,
                config.cache_dir / "snapshots",
            )
        self.audio_fetcher = audio_fetcher if audio_fetcher is not None else AudioFetcher()
        self.transcripts = TranscriptService(config)
        self._progress = progress or (lambda msg: None)
        self._cancel_check = cancel_check
        self._concurrency = max(1, int(config.bilibili.max_concurrency or 1))
        self._item_sem = asyncio.Semaphore(self._concurrency)
        # 画面采样不可用时（没 ffmpeg / 没视频来源）只记一次原因，
        # 不要每条视频都刷一行“取帧失败”，那会让人以为是自己环境坏了。
        self._visual_blocked_reason: str | None = None
        self._visual_blocked_logged = False
        # 视觉模型失败后，后续视频不再尝试画面采样（只记一次）
        self._visual_model_failed = False

    def _is_cancelled(self) -> bool:
        if self._cancel_check is None:
            return False
        try:
            return bool(self._cancel_check())
        except Exception:
            return False

    # ------------------------------------------------------------------ 资源
    @contextlib.asynccontextmanager
    async def _resources(self, *, stage: str = "llm"):
        async with contextlib.AsyncExitStack() as stack:
            bili = self.bili
            if bili is None:
                bili = BilibiliClient(self.config.bilibili)
                await stack.enter_async_context(bili)
            llm = self._llm
            if llm is None:
                def _record_usage(item: dict[str, Any]) -> None:
                    today_str = datetime.now(self.tz).strftime("%Y-%m-%d")
                    self.store.record_llm_usage(
                        local_date=today_str,
                        model=str(item.get("model") or self.config.llm.item_model),
                        stage=stage,
                        prompt_tokens=int(item.get("prompt_tokens") or 0),
                        completion_tokens=int(item.get("completion_tokens") or 0),
                        total_tokens=int(item.get("total_tokens") or 0),
                        duration_ms=int(item.get("duration_ms") or 0),
                        retries=int(item.get("retries") or 0),
                    )

                llm = LLMClient(
                    self.config.llm,
                    on_event=self._log,
                    on_usage=_record_usage,
                )
                await stack.enter_async_context(llm)
            yield bili, llm

    def _log(self, msg: str, stage: str = "任务", level: str = "INFO", *, safe: str | None = None) -> None:
        if isinstance(msg, ProgressEvent):
            self._progress(msg)
        else:
            self._progress(ProgressEvent(msg, safe=safe if safe is not None else msg,
                                         stage=stage, level=level))

    # ------------------------------------------------------------------ 抓取
    async def ingest(self, date: str, *, max_pages: int = 60) -> int:
        """把某天（本地时区）的观看历史写入库。"""
        start_ts, end_ts = date_window(date, self.tz)
        async with self._resources() as (bili, _llm):
            raw_items = await bili.fetch_history(
                max_pages=max_pages, start_ts=start_ts, end_ts=end_ts
            )
        events: list[WatchEvent] = []
        skipped_types: dict[str, int] = {}
        for raw in raw_items:
            data = history_item_to_event(raw, self.tz)
            if data is None:
                business = str(raw.get("business") or "unknown")
                skipped_types[business] = skipped_types.get(business, 0) + 1
                continue
            if data["event_type"] not in ("archive", "pgc"):
                skipped_types[data["event_type"]] = skipped_types.get(data["event_type"], 0) + 1
                continue
            events.append(WatchEvent(**data))
        changed = self.store.upsert_events(events)
        self._log(f"抓取完成，共 {len(events)} 条（新增/更新 {changed} 条）", "抓取")
        if skipped_types:
            self._log(f"已忽略非视频条目 {sum(skipped_types.values())} 条", "抓取")
        return changed

    # ------------------------------------------------------------------ 单条
    async def process_day(self, date: str, *, force: bool = False) -> RunSummary:
        self._visual_model_failed = False
        self._visual_blocked_logged = False
        self._visual_blocked_reason = None
        summary = RunSummary(date=date)
        events = self.store.events_for_date(date)
        summary.watched = len(events)
        if self.config.digest.merge_repeats:
            events = _merge_repeats(events)

        todo: list[WatchEvent] = []
        skip_watched = int(getattr(self.config.digest, "skip_watched_under_sec", 0) or 0)
        for ev in events:
            if ev.duration and ev.duration < self.config.digest.skip_under_sec:
                summary.skipped += 1
                continue
            if skip_watched > 0 and ev.watched_seconds > 0 and ev.watched_seconds < skip_watched:
                summary.skipped += 1
                continue
            # 单条总结仍由用户显式全量重跑刷新；只有当日分析按输入失效。
            existing = None if force else self.store.get_video_digest(ev.bvid)
            if existing and existing.get("status") == "done":
                summary.skipped += 1
                continue
            todo.append(ev)
        todo = todo[: self.config.digest.max_videos_per_day]
        total_todo = len(todo)
        self._log(f"共 {summary.watched} 条记录，待总结 {total_todo} 条（跳过 {summary.skipped} 条）")

        async with self._resources(stage="item") as (bili, llm):
            queue: asyncio.Queue[tuple[int, WatchEvent]] = asyncio.Queue()
            for idx, ev in enumerate(todo, 1):
                queue.put_nowait((idx, ev))

            consecutive_errors = 0
            abort_reason = ""

            def trip_if_needed(kind: str, message: str) -> bool:
                """记一次失败，达到阻断阈值则熔断停止整个任务；返回是否已熔断。"""
                nonlocal consecutive_errors, abort_reason
                consecutive_errors += 1
                fatal = _is_fatal_llm_error(message)
                if (fatal and consecutive_errors >= 2) or consecutive_errors >= 3:
                    abort_reason = f"连续 {consecutive_errors} 条{kind}：{message[:120]}"
                    summary.circuit_broken = abort_reason
                    self._log(f"连续 {consecutive_errors} 条{kind}，已触发熔断停止，已完成条目已保存", "任务", "ERROR")
                    return True
                return False
            async def worker() -> None:
                nonlocal consecutive_errors, abort_reason
                while True:
                    if abort_reason or bili.stop_requested:
                        return
                    if self._is_cancelled():
                        summary.cancelled = True
                        abort_reason = "任务已手动停止"
                        self._log("任务已手动停止（已完成条目已保存，下次点「生成」可继续补跑）", "任务", "WARN")
                        return
                    try:
                        idx, ev = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    token = current_item.set(f"{idx}/{total_todo}")
                    try:
                        result = await self._process_one(bili, llm, ev)
                        summary.processed += 1
                        if (result.to_store().get("visual") or {}).get("evidence_quality") == "weak":
                            summary.weak_evidence += 1
                        item_status = getattr(result, "status", "done")
                        item_err = getattr(result, "error", "")
                        if item_status == "partial":
                            summary.degraded += 1
                        if item_status == "partial" and item_err:
                            if trip_if_needed("模型调用失败", item_err):
                                return
                        else:
                            consecutive_errors = 0
                    except RiskControlError as exc:
                        summary.stopped_by_risk = True
                        summary.failed.append({"bvid": ev.bvid, "title": ev.title,
                                               "reason": f"风控停止：{exc}"})
                        self._log("已按风控策略停止", "风控", "ERROR")
                        return
                    except Exception as exc:  # 单条失败不中断整体
                        err_msg = str(exc)
                        summary.failed.append({"bvid": ev.bvid, "title": ev.title,
                                               "reason": err_msg[:200]})
                        self.store.save_video_digest(ev.bvid, {
                            "status": "failed",
                            "error": err_msg[:500],
                            "watch_minutes": round(ev.watched_seconds / 60, 1),
                        })
                        self._log(f"单条处理失败（{safe_error(exc)}）", "单条", "ERROR")
                        if trip_if_needed("处理失败", err_msg):
                            return
                    finally:
                        current_item.reset(token)

            workers = [
                asyncio.create_task(worker())
                for _ in range(min(self._concurrency, total_todo or 1))
            ]
            await asyncio.gather(*workers)

            summary.token_usage = llm.usage.as_dict()
        self._log(
            f"单条处理结束：完成 {summary.processed}（含降级 {summary.degraded}） / 跳过 {summary.skipped} / 失败 {len(summary.failed)}"
            f"（合计 {count(summary.token_usage.get('total_tokens'))} tokens）", "任务",
            "WARN" if summary.failed or summary.degraded else "INFO",
        )
        return summary

    async def _process_one(
        self, bili: BilibiliClient, llm: LLMClient, ev: WatchEvent
    ) -> VideoResult:
        async with self._item_sem:
            # 上游已熔断时先快速失败，不要再白跑字幕/ASR/抽帧
            if getattr(llm, "upstream_blocked", False):
                raise LLMError(
                    "上游模型服务暂时不可用（连续失败已暂停调用），"
                    "已完成条目已保存；稍后点「生成」可继续补跑"
                )
            started = time.monotonic()
            self._log(f"开始处理视频 · {ev.title[:40]}", "单条", safe="开始处理视频")
            meta = self.store.get_video_meta(ev.bvid)
            if meta is None:
                try:
                    meta = await bili.fetch_video_meta(ev.bvid)
                    self.store.save_video_meta(ev.bvid, meta)
                except RiskControlError:
                    raise
                except BilibiliError as exc:
                    self._log("视频详情获取失败，使用历史记录", "元数据", "WARN")
                    meta = {
                        "bvid": ev.bvid, "title": ev.title, "up_name": ev.up_name,
                        "duration": ev.duration, "desc": "", "tags": [], "category": "",
                        "stat": {}, "error": str(exc),
                    }

            transcript_row = self.store.get_transcript(ev.bvid)
            # 不可用的（空/过短）字幕不复用：当时可能只是网络抖动，或 B 站 AI 字幕尚未生成
            if transcript_row is not None and int(transcript_row.get("chars") or 0) >= 80:
                transcript = Transcript(
                    bvid=ev.bvid, source=transcript_row["source"],
                    text=transcript_row["text"], segments=transcript_row["segments"],
                    coverage=transcript_row["coverage"], language=transcript_row["language"],
                    notes=transcript_row["notes"],
                )
            else:
                transcript = await self.transcripts.obtain(
                    bili, ev.bvid,
                    duration=meta.get("duration") or ev.duration,
                    aid=meta.get("aid") or ev.aid,
                    cid=meta.get("cid"),
                    title=meta.get("title") or ev.title,
                    tags=list(meta.get("tags") or []),
                    audio_fetcher=self.audio_fetcher if self.audio_fetcher.available else None,
                )
                self.store.save_transcript(
                    ev.bvid, source=transcript.source, language=transcript.language,
                    text=transcript.text, segments=transcript.segments,
                    coverage=transcript.coverage, notes=transcript.notes,
                )

            if transcript.usable:
                source = {"cc": "人工字幕", "ai": "自动字幕", "asr": "语音识别"}.get(transcript.source, "字幕")
                self._log(f"{source} {transcript.chars} 字（覆盖 {transcript.coverage:.0%}）", "字幕")
            else:
                self._log("无可用字幕，使用标题和简介", "字幕", "WARN")

            visual = VisualResult()
            needs_visual = not self._visual_model_failed and self._needs_visual(transcript)
            if self._visual_model_failed:
                visual.skipped_reason = "视觉模型调用失败，本次已暂停采样"
            elif needs_visual and not llm.has_vision:
                self._visual_blocked_reason = visual.skipped_reason = "未配置多模态模型"
                self._log("未配置多模态模型，本次跳过画面采样", "视觉", "WARN")
            elif needs_visual:
                try:
                    with progress_stage("视觉", self._log):
                        visual = await run_visual_stage(
                            llm=llm,
                            settings=self.config.vision,
                            bvid=ev.bvid,
                            title=meta.get("title") or ev.title,
                            up_name=meta.get("up_name") or ev.up_name,
                            duration=meta.get("duration") or ev.duration or 0,
                            transcript=transcript,
                            watched_seconds=ev.watched_seconds,
                            frame_fetcher=self.frame_fetcher,
                            out_dir=self.config.cache_dir / "frames" / ev.bvid,
                        )
                except LLMError:
                    if not self._visual_model_failed:
                        self._log("本次任务降级为文本总结，后续视频跳过画面采样", "视觉", "WARN")
                    self._visual_model_failed = True
                    visual = VisualResult(skipped_reason="视觉模型调用失败")
                if visual.frames:
                    self.store.save_frame_notes(
                        ev.bvid, model=visual.model,
                        frames=[f.as_dict() for f in visual.frames],
                        summary=visual.summary,
                    )
            elif self._visual_blocked_reason:
                visual.skipped_reason = "视觉通道不可用"
            elif not self.config.vision.enabled:
                visual.skipped_reason = "视觉通道已关闭"

            # 熔断期：不再逐条磨下去，直接抛出让 worker 快速停止整个任务
            if getattr(llm, "upstream_blocked", False):
                raise LLMError(
                    "上游模型服务暂时不可用（连续失败已暂停调用），"
                    "已完成条目已保存；稍后点「生成」可继续补跑"
                )

            vocab_candidates: dict[str, list[str]] | None = None
            if getattr(llm.settings, "api_key", ""):
                vocab_mod.ensure_seeds(self.store)
                vocab_candidates = vocab_mod.all_candidates(self.store)

            self._log("开始生成单条总结", "总结")
            summarizer = VideoSummarizer(llm, self.config.llm)
            with progress_stage("总结", self._log):
                result = await summarizer.summarize(
                    meta=meta, transcript=transcript, visual=visual,
                    watched_seconds=ev.watched_seconds,
                    vocab_candidates=vocab_candidates,
                )
            payload = result.to_store()
            payload["watch_minutes"] = round(ev.watched_seconds / 60, 1)
            self.store.save_video_digest(ev.bvid, payload)

            # 打标：优先复用总结阶段内联产出的 taxonomy，缺失时再回退单独请求/规则分类
            try:
                title_val = meta.get("title") or ev.title
                up_val = meta.get("up_name") or ev.up_name
                category_val = meta.get("category") or ""
                tags_val = list(meta.get("tags") or []) or list(result.tags or [])
                desc_val = meta.get("desc") or ""
                duration_val = meta.get("duration") or ev.duration or 0

                tag_result = resolve_taxonomy_data(
                    result.taxonomy_raw,
                    store=self.store,
                    title=title_val,
                    up=up_val,
                    category=category_val,
                    tags=tags_val,
                    desc=desc_val,
                    duration=duration_val,
                )
                if tag_result is None:
                    # 若总结阶段已因模型故障降级，打标直接退回规则分类，避免重复触发故障接口
                    tag_llm = None if result.status == "partial" else llm
                    with progress_stage("打标", self._log):
                        tag_result = await tag_video(
                            tag_llm,
                            store=self.store,
                            title=title_val,
                            up=up_val,
                            category=category_val,
                            tags=tags_val,
                            desc=desc_val,
                            duration=duration_val,
                            excerpt=(transcript.text or "")[:600],
                        )
                self.store.save_video_tags(ev.bvid, tag_payload(tag_result))
            except Exception as exc:  # 打标失败不该让整条流水线失败
                self._log(f"打标失败（{safe_error(exc)}）", "打标", "WARN")

            elapsed = time.monotonic() - started
            u = result.token_usage or {}
            partial = result.status == "partial"
            outcome = "总结降级保存" if partial else "单条完成"
            self._log(
                f"{outcome}（总结输入 {count(u.get('prompt_tokens'))} / "
                f"输出 {count(u.get('completion_tokens'))} tokens，整条耗时 {elapsed:.1f} 秒）",
                "单条", "WARN" if partial else "INFO",
            )
            return result

    def _visual_unavailable_reason(self) -> str | None:
        """整条视觉通道是否可用；不可用时返回原因（只记一次日志）。"""
        if not self.config.vision.enabled:
            return "视觉通道已关闭"
        probe = getattr(self.frame_fetcher, "unavailable_reason", None)
        if callable(probe):
            return probe()
        return None

    def _needs_visual(self, transcript: Transcript) -> bool:
        v = self.config.vision
        if not v.enabled:
            return False
        blocked = self._visual_blocked_reason
        if blocked is None and not self._visual_blocked_logged:
            blocked = self._visual_unavailable_reason()
            if blocked:
                self._visual_blocked_reason = blocked
                self._visual_blocked_logged = True
                reason = "取帧来源不可用"
                if "SESSDATA" in blocked:
                    reason = "缺少登录信息（SESSDATA）"
                elif "未找到 ffmpeg" in blocked:
                    reason = "未找到 ffmpeg"
                elif "未配置本地视频来源" in blocked:
                    reason = "未配置本地视频来源"
                self._log(f"视觉通道不可用，{reason}，本次跳过画面采样", "视觉", "WARN")
        if blocked:
            return False
        if transcript.chars < v.run_when_transcript_chars_below:
            return True
        if transcript.coverage and transcript.coverage < v.run_when_subtitle_coverage_below:
            return True
        return False

    # ------------------------------------------------------------------ 汇总
    async def build_report(self, date: str, *, force: bool = False) -> dict[str, Any]:
        events = self.store.events_for_date(date)
        if self.config.digest.merge_repeats:
            events = _merge_repeats(events)
        bvids = [ev.bvid for ev in events]
        digests = self.store.digests_for_bvids(bvids)
        metas = {b: (self.store.get_video_meta(b) or {}) for b in bvids}

        # 历史记录接口常把 duration 给成 0，真实时长在 video_meta 里。
        # 不回填的话，完播率会恒为 0%、时长分布全部失真。
        for ev in events:
            if not ev.duration:
                meta_duration = int(metas.get(ev.bvid, {}).get("duration") or 0)
                if meta_duration:
                    ev.duration = meta_duration

        stats = compute_stats(events, digests, self.tz, date)
        stats_payload = stats.as_dict()
        items = build_items_payload(events, digests, metas)
        fingerprint = _daily_analysis_fingerprint(
            date=date, stats=stats_payload, items=items, config=self.config,
        )

        cached = None if force else self.store.get_daily_digest(date)
        cache_metadata = _daily_cache_metadata(cached)
        if (cached and cached.get("status") == "done" and cached.get("overview_md")
                and cache_metadata.get("fingerprint") == fingerprint):
            self._log("今日概览命中缓存，跳过模型调用", "概览")
            analysis = {
                "overview_md": cached["overview_md"],
                "themes": cached["themes"],
                "insights": cached["insights"],
                "highlights": cache_metadata.get("highlights") or [],
                "ads_note": cache_metadata.get("ads_note") or "",
                "trends": cached.get("trends") or {},
            }
        elif not self.config.llm.has_key:
            # 没有配模型时仍然要出一份“纯统计”的日报：接上历史记录就能用，
            # 用户可以先看数据结构再决定要不要接大模型。
            self._log("未配置模型密钥，本次只生成统计版日报", "概览", "WARN")
            analysis = {
                "overview_md": "",
                "themes": [],
                "insights": [{
                    "type": "提示",
                    "text": "未配置 LLM API Key，本次日报只有统计数据；"
                            "配置后重跑 `gaze report --force` 即可补上 AI 总结。",
                }],
                "trends": {},
            }
        else:
            await self._write_cache_cover(events, metas)
            self._log("正在生成今日概览", "概览")
            async with self._resources(stage="digest") as (_bili, llm):
                analyzer = DailyAnalyzer(llm)
                with progress_stage("概览", self._log):
                    result = await analyzer.analyze(
                        date=date, stats=stats, items=items,
                        model=self.config.llm.digest_model,
                        max_tokens=self.config.llm.max_tokens,
                    )
                usage = llm.usage.as_dict()
            self._log(
                ("今日概览完成" if not result.error else "今日概览未生成，已保留单条总结并使用本地统计")
                + f"（本次概览合计 {count(result.token_usage.get('total_tokens'))} tokens）",
                "概览", "WARN" if result.error else "INFO",
            )
            analysis = {
                "overview_md": result.overview_md,
                "themes": result.themes,
                "insights": result.insights,
                "highlights": result.highlights,
                "ads_note": result.ads_note,
                "trends": result.trends,
            }
            self.store.save_daily_digest(date, {
                "status": "done" if not result.error else "partial",
                "stats": {
                    **stats_payload,
                    _DAILY_CACHE_KEY: {
                        "fingerprint": fingerprint,
                        "highlights": result.highlights,
                        "ads_note": result.ads_note,
                    },
                },
                "overview_md": result.overview_md,
                "themes": result.themes,
                "insights": result.insights,
                "trends": result.trends,
                "token_usage": usage,
                "error": result.error,
            })

        vocab_mod.ensure_seeds(self.store)
        vocab_mod.sync_labels(self.store)
        tag_map = self.store.tags_for_bvids(bvids)
        bundle = build_bundle(
            date=date, stats=stats_payload, events=events, digests=digests, metas=metas,
            analysis=analysis, tz=self.tz,
            cover_dir=self.config.cache_dir / "covers",
            inline_thumbnails=self.config.render.inline_thumbnails,
            mask_creators=self.config.mask_creators,
            tag_map=tag_map,
        )
        self._log("正在渲染日报", "渲染")
        written = save_report(
            bundle, self.config.export_dir,
            formats=self.config.render.formats,
            filename=self.config.render.filename,
        )
        self._log("日报生成完成", "渲染")
        return {
            "files": {k: str(v) for k, v in written.items()},
            "stats": stats_payload,
            "items": len(bundle.items),
            # 供 Webhook 推送复用，避免再算一遍
            "analysis": analysis,
            "push_items": [
                {"title": it["title"], "one_liner": it["one_liner"]}
                for it in bundle.items
            ],
        }

    async def _write_cache_cover(
        self, events: Sequence[WatchEvent], metas: dict[str, dict[str, Any]]
    ) -> None:
        """把封面图下载到本地缓存，供 HTML 内嵌（失败就退回远程 URL）。"""
        if not self.config.render.inline_thumbnails:
            return
        cover_dir = self.config.cache_dir / "covers"
        cover_dir.mkdir(parents=True, exist_ok=True)
        urls = []
        for ev in events:
            url = ev.cover_url or (metas.get(ev.bvid) or {}).get("cover_url")
            if url:
                urls.append(url)
        if not urls:
            return
        from .render.report import _local_cover, copy_cover

        missing = [u for u in urls if _local_cover(u, cover_dir) is None]
        if not missing:
            return
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            async def one(url: str) -> None:
                try:
                    resp = await client.get(url, headers={"Referer": "https://www.bilibili.com/"})
                    if resp.status_code >= 400 or len(resp.content) > 400_000:
                        return
                    tmp = cover_dir / f".tmp-{abs(hash(url))}"
                    tmp.write_bytes(resp.content)
                    copy_cover(tmp, cover_dir, url)
                    tmp.unlink(missing_ok=True)
                except (httpx.HTTPError, OSError):
                    return

            await asyncio.gather(*(one(u) for u in missing[:40]))

    # ------------------------------------------------------------------ 一键
    async def run(
        self,
        *,
        date: str | None = None,
        ingest: bool = True,
        force: bool = False,
        skip_digest: bool = False,
    ) -> dict[str, Any]:
        target = date or self.default_date()
        result: dict[str, Any] = {"date": target}
        if ingest:
            await self.ingest(target)
        run_summary = await self.process_day(target, force=force)
        result["processed"] = run_summary.processed
        result["skipped"] = run_summary.skipped
        result["failed"] = run_summary.failed
        result["weak_evidence"] = run_summary.weak_evidence
        result["stopped_by_risk"] = run_summary.stopped_by_risk
        if not skip_digest:
            # 本轮有新总结时，当日汇总必须重算，否则会出现「新增了视频但分析还是旧的」
            report = await self.build_report(
                target, force=force or run_summary.processed > 0
            )
            result.update(report)
            if self.config.webhook.configured:
                from .notify.webhook import push_daily

                push = await push_daily(
                    self.config.webhook, date=target, stats=report.get("stats") or {},
                    analysis=report.get("analysis") or {},
                    items=report.get("push_items") or [],
                )
                result["webhook"] = push.as_dict()
                self._log(
                    "Webhook 推送" + ("成功" if push.ok else "失败"), "推送", "INFO" if push.ok else "ERROR",
                )
        return result

    def default_date(self) -> str:
        now = datetime.now(self.tz)
        if self.config.digest.window == "today":
            return now.strftime("%Y-%m-%d")
        return (now - timedelta(days=1)).strftime("%Y-%m-%d")


def _merge_repeats(events: Sequence[WatchEvent]) -> list[WatchEvent]:
    """同一视频当天看了多次 → 合并为一条，累计观看时长取最大值，保留最早观看时间。"""
    merged: dict[str, WatchEvent] = {}
    order: list[str] = []
    for ev in events:
        prev = merged.get(ev.bvid)
        if prev is None:
            merged[ev.bvid] = ev
            order.append(ev.bvid)
            continue
        prev.video_time = max(prev.video_time, ev.video_time)
        prev.progress = max(prev.progress, ev.progress)
        prev.duration = prev.duration or ev.duration
    return [merged[b] for b in order]
