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
    TREND_PROMPT,
    TREND_SYSTEM,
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
from .llm.client import LLMClient
from .render.report import build_bundle, save_report
from .store import Store, WatchEvent
from .summarize.video import VideoResult, VideoSummarizer
from . import vocab as vocab_mod
from .tagging import tag_payload, tag_video
from .transcript.pipeline import AudioFetcher, Transcript, TranscriptService
from .vision.sampler import FFmpegFrameFetcher, FrameFetcher, VisualResult, run_visual_stage


# 在日报的 stats_json 中附带缓存私有数据，不改库表，也不放入导出统计。
_DAILY_CACHE_KEY = "_analysis_cache"

# 提示词本身也是分析输入：改了提示词就该重新分析。
_DIGEST_PROMPT_FINGERPRINT = hashlib.sha256(
    "\x00".join([OVERVIEW_SYSTEM, OVERVIEW_PROMPT, TREND_SYSTEM, TREND_PROMPT]).encode("utf-8")
).hexdigest()


def _daily_analysis_fingerprint(
    *,
    date: str,
    stats: dict[str, Any],
    items: Sequence[dict[str, Any]],
    history: Sequence[dict[str, Any]],
    config: Config,
) -> str:
    """把“会影响当日分析结论的输入”压成一个稳定指纹。

    只有统计、喂给模型的明细、趋势历史、模型/提示词设置都没变时，
    才允许复用缓存的分析正文；任意一项变了都要重算，
    否则会出现「数据或模型变了，日报结论还是旧的」。
    """
    payload = {
        "version": 1,
        "date": date,
        "stats": stats,
        "items": list(items),
        "history": list(history),
        "llm": {
            "base_url": config.llm.base_url,
            "digest_model": config.llm.digest_model,
            "temperature": config.llm.temperature,
        },
        "digest": {
            "include_trend": config.digest.include_trend,
            "trend_days": config.digest.trend_days,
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
    ):
        self.config = config
        self.tz = ZoneInfo(config.timezone)
        self.store = store or Store(config.db_path)
        self.bili = bili
        self._llm = llm
        self.frame_fetcher = frame_fetcher if frame_fetcher is not None else FFmpegFrameFetcher()
        self.audio_fetcher = audio_fetcher if audio_fetcher is not None else AudioFetcher()
        self.transcripts = TranscriptService(config)
        self._progress = progress or (lambda msg: None)
        self._concurrency = max(1, int(config.bilibili.max_concurrency or 1))
        self._item_sem = asyncio.Semaphore(self._concurrency)

    # ------------------------------------------------------------------ 资源
    @contextlib.asynccontextmanager
    async def _resources(self):
        async with contextlib.AsyncExitStack() as stack:
            bili = self.bili
            if bili is None:
                bili = BilibiliClient(self.config.bilibili)
                await stack.enter_async_context(bili)
            llm = self._llm
            if llm is None:
                llm = LLMClient(self.config.llm)
                await stack.enter_async_context(llm)
            yield bili, llm

    def _log(self, msg: str) -> None:
        self._progress(msg)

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
        self._log(f"抓取完成：{date} 共 {len(events)} 条（新增/更新 {changed} 条）")
        if skipped_types:
            self._log(
                "已忽略非视频条目：" +
                "、".join(f"{k} {v} 条" for k, v in skipped_types.items())
            )
        return changed

    # ------------------------------------------------------------------ 单条
    async def process_day(self, date: str, *, force: bool = False) -> RunSummary:
        summary = RunSummary(date=date)
        events = self.store.events_for_date(date)
        if self.config.digest.merge_repeats:
            events = _merge_repeats(events)

        todo: list[WatchEvent] = []
        for ev in events:
            if ev.duration and ev.duration < self.config.digest.skip_under_sec:
                summary.skipped += 1
                continue
            # 单条总结仍由用户显式全量重跑刷新；只有当日分析按输入失效。
            existing = None if force else self.store.get_video_digest(ev.bvid)
            if existing and existing.get("status") == "done":
                summary.skipped += 1
                continue
            todo.append(ev)
        todo = todo[: self.config.digest.max_videos_per_day]
        self._log(f"{date} 共 {len(events)} 条记录，待总结 {len(todo)} 条")

        async with self._resources() as (bili, llm):
            queue: asyncio.Queue[WatchEvent] = asyncio.Queue()
            for ev in todo:
                queue.put_nowait(ev)

            async def worker() -> None:
                while True:
                    try:
                        ev = queue.get_nowait()
                    except asyncio.QueueEmpty:
                        return
                    if bili.stop_requested:
                        return
                    try:
                        result = await self._process_one(bili, llm, ev)
                        summary.processed += 1
                        if (result.to_store().get("visual") or {}).get("evidence_quality") == "weak":
                            summary.weak_evidence += 1
                    except RiskControlError as exc:
                        summary.stopped_by_risk = True
                        summary.failed.append({"bvid": ev.bvid, "title": ev.title,
                                               "reason": f"风控停止：{exc}"})
                        self._log(f"已按风控策略停止：{exc}")
                        return
                    except Exception as exc:  # 单条失败不中断整体
                        summary.failed.append({"bvid": ev.bvid, "title": ev.title,
                                               "reason": str(exc)[:200]})
                        self.store.save_video_digest(ev.bvid, {
                            "status": "failed",
                            "error": str(exc)[:500],
                            "watch_minutes": round(ev.watched_seconds / 60, 1),
                        })
                        self._log(f"× {ev.title[:24]} 失败：{exc}")

            workers = [
                asyncio.create_task(worker())
                for _ in range(min(self._concurrency, len(todo) or 1))
            ]
            await asyncio.gather(*workers)

            summary.token_usage = llm.usage.as_dict()
        return summary

    async def _process_one(
        self, bili: BilibiliClient, llm: LLMClient, ev: WatchEvent
    ) -> VideoResult:
        async with self._item_sem:
            self._log(f"→ {ev.title[:30]}")
            meta = self.store.get_video_meta(ev.bvid)
            if meta is None:
                try:
                    meta = await bili.fetch_video_meta(ev.bvid)
                    self.store.save_video_meta(ev.bvid, meta)
                except RiskControlError:
                    raise
                except BilibiliError as exc:
                    meta = {
                        "bvid": ev.bvid, "title": ev.title, "up_name": ev.up_name,
                        "duration": ev.duration, "desc": "", "tags": [], "category": "",
                        "stat": {}, "error": str(exc),
                    }

            transcript_row = self.store.get_transcript(ev.bvid)
            if transcript_row is not None:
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

            visual = VisualResult()
            if self._needs_visual(transcript):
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
                if visual.frames:
                    self.store.save_frame_notes(
                        ev.bvid, model=visual.model,
                        frames=[f.as_dict() for f in visual.frames],
                        summary=visual.summary,
                    )
            elif not self.config.vision.enabled:
                visual.skipped_reason = "视觉通道已关闭"

            summarizer = VideoSummarizer(llm, self.config.llm)
            result = await summarizer.summarize(
                meta=meta, transcript=transcript, visual=visual,
                watched_seconds=ev.watched_seconds,
            )
            payload = result.to_store()
            payload["watch_minutes"] = round(ev.watched_seconds / 60, 1)
            self.store.save_video_digest(ev.bvid, payload)

            # 打标：规则先行，有模型时由模型校正。失败不影响总结结果。
            try:
                tag_result = await tag_video(
                    llm,
                    store=self.store,
                    title=meta.get("title") or ev.title,
                    up=meta.get("up_name") or ev.up_name,
                    category=meta.get("category") or "",
                    tags=list(meta.get("tags") or []) or list(result.tags or []),
                    desc=meta.get("desc") or "",
                    duration=meta.get("duration") or ev.duration or 0,
                    excerpt=(transcript.text or "")[:600],
                )
                self.store.save_video_tags(ev.bvid, tag_payload(tag_result))
            except Exception as exc:  # 打标失败不该让整条流水线失败
                self._log(f"! 打标失败 {ev.bvid}: {exc}")

            return result

    def _needs_visual(self, transcript: Transcript) -> bool:
        v = self.config.vision
        if not v.enabled:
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
        history: list[dict[str, Any]] = []
        if self.config.digest.include_trend:
            history = self.store.recent_digest_tags(self.config.digest.trend_days, date)
        fingerprint = _daily_analysis_fingerprint(
            date=date, stats=stats_payload, items=items, history=history, config=self.config,
        )

        cached = None if force else self.store.get_daily_digest(date)
        cache_metadata = _daily_cache_metadata(cached)
        if (cached and cached.get("status") == "done" and cached.get("overview_md")
                and cache_metadata.get("fingerprint") == fingerprint):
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
            self._log("未配置 LLM API Key：本次只生成统计版日报（不含 AI 总结）")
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
            async with self._resources() as (_bili, llm):
                analyzer = DailyAnalyzer(llm)
                result = await analyzer.analyze(
                    date=date, stats=stats, items=items, history=history,
                    enable_trend=self.config.digest.include_trend,
                    trend_days=self.config.digest.trend_days,
                    model=self.config.llm.digest_model,
                )
                usage = llm.usage.as_dict()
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
        written = save_report(
            bundle, self.config.export_dir,
            formats=self.config.render.formats,
            filename=self.config.render.filename,
        )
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
                    "Webhook 推送" + ("成功" if push.ok else f"失败：{push.detail}")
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
