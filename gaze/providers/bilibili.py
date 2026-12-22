"""Bridge current acquisition and single-BV SQLite storage to the media contracts."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from ..core.media import AnalysisRequest, FrameSource, Materials, MediaIdentity, MediaMetadata, TextEvidence
from ..core.quality import min_chars, timeline_mismatch
from ..asr.pipeline import SpeechBatch
from .bilibili_audio import audio_file
from ..fetch.bilibili import BilibiliClient, BilibiliError, RiskControlError, date_window, history_item_to_event
from ..store import Store, WatchEvent
from ..transcript.pipeline import AudioFetcher, TranscriptService, require_bvid
from ..vision.sampler import FFmpegFrameFetcher, FrameFetcher
from ..vision.snapshot import BilibiliSnapshotFetcher


def describe_block(reason: str) -> str:
    if 'SESSDATA' in reason:
        return '缺少登录信息（SESSDATA）'
    for message in ('未找到 ffmpeg', '未配置本地视频来源'):
        if message in reason:
            return message
    return '取帧来源不可用'


def default_frames(config):
    v = config.vision
    if v.video_dir or v.video_cmd:
        return FFmpegFrameFetcher(video_dir=v.video_dir or None, video_cmd=v.video_cmd or None,
                                  ffmpeg=v.ffmpeg or None)
    return BilibiliSnapshotFetcher(config.bilibili, config.cache_dir / 'snapshots')


async def history_for_day(client, day, tz, max_pages):
    start, end = date_window(day, tz)
    rows = await client.fetch_history(max_pages=max_pages, start_ts=start, end_ts=end)
    events = []
    skipped = 0
    for raw in rows:
        data = history_item_to_event(raw, tz)
        if data is None or data['event_type'] not in ('archive', 'pgc'):
            skipped += 1
        else:
            events.append(WatchEvent(**data))
    return events, skipped


def request_bvid(media: MediaIdentity) -> str:
    # Storage supports parts, but the current acquisition path still uses the default page.
    if media.platform != 'bilibili' or media.part_id:
        raise ValueError('当前抓取入口仅支持未指定分集的 B 站视频')
    return require_bvid(media.external_id, error_cls=ValueError)


def _target(meta, fallback_duration):
    pages = meta.get('pages') or []
    cid = meta.get('cid') or (pages[0].get('cid') if pages else None)
    page = next((p for p in pages if p.get('cid') == cid), {})
    return cid, page.get('duration') or meta.get('duration') or fallback_duration or 0


def _bad_track(row, duration):
    return bool(row and timeline_mismatch(row.get('segments'), duration))


def reusable_digest(store: Store, event: WatchEvent) -> bool:
    existing = store.get_video_digest(event.bvid)
    if not existing or existing.get('status') != 'done':
        return False
    _, duration = _target(store.get_video_meta(event.bvid) or {}, event.duration)
    return not _bad_track(store.get_transcript(event.bvid), duration)


@dataclass
class BilibiliProvider:
    client: BilibiliClient
    store: Store
    transcripts: TranscriptService
    audio: AudioFetcher
    frames: FrameFetcher | None
    cache_dir: Path
    log: Callable
    history: WatchEvent | None = None
    speech: SpeechBatch | None = None

    async def prepare(self, request: AnalysisRequest) -> Materials:
        key = request_bvid(request.media)
        ev = self.history
        if ev and ev.bvid != key:
            raise ValueError('观看记录与请求的视频不一致')
        meta = self.store.get_video_meta(request.media)
        if meta is None or request.force:
            try:
                fetched = await self.client.fetch_video_meta(key)
                if fetched.get('bvid') and fetched['bvid'] != key:
                    raise ValueError('返回的视频标识与请求不一致')
                meta = fetched
                self.store.save_video_meta(request.media, meta)
            except RiskControlError:
                raise
            except BilibiliError:
                if not meta and not ev:
                    raise
                self.log('视频详情获取失败，使用已有信息', '元数据', 'WARN')
                meta = meta or {}

        cid, duration = _target(meta, ev.duration if ev else 0)
        metadata = MediaMetadata(
            identity=request.media, title=meta.get('title') or (ev.title if ev else ''),
            creator=meta.get('up_name') or (ev.up_name if ev else ''), duration=duration,
            description=meta.get('desc') or '', category=meta.get('category') or '',
            tags=tuple(meta.get('tags') or []), stats=meta.get('stat') or {},
        )
        row = self.store.get_transcript(request.media)
        minimum = min_chars(duration)
        previous = None
        if _bad_track(row, duration):
            self.log('缓存字幕时间轴异常，跳过旧字幕并重新获取', '字幕', 'WARN')
            row = None
        elif request.force and row and row.get('source') in ('ai', 'cc'):
            previous = row if row.get('chars', 0) >= minimum else None
            row = None
        if row and int(row.get('chars') or 0) >= minimum:
            text = _cached_text(row, duration)
        else:
            track = await self.transcripts.obtain(
                self.client, key, duration=duration, aid=meta.get('aid') or (ev.aid if ev else None),
                cid=cid, title=metadata.title, tags=list(metadata.tags),
                audio_fetcher=self.audio if self.audio.available else None,
            )
            text = TextEvidence(track.source, track.text, track.segments, track.coverage,
                                track.language, track.notes, duration)
            if reason := timeline_mismatch(text.segments, duration):
                text = TextEvidence(notes=reason)
            if not text.usable and previous:
                return Materials(metadata, _cached_text(previous, duration), self._frames(key))
            if (not text.usable and self.speech and not self.audio.available
                    and 'asr' in self.transcripts.config.prefer_sources
                    and duration <= self.transcripts.asr.max_duration_sec and len(meta.get('pages') or []) <= 1):
                def cached():
                    saved = self.store.get_transcript(request.media)
                    if saved and saved['chars'] >= minimum and not _bad_track(saved, duration):
                        return _cached_text(saved, duration)
                    return None
                text = await self.speech.obtain(request.media, duration,
                    lambda stop: audio_file(key, duration, self.speech.root, stop), cached) or text
            if self.speech and self.speech.cancelled():
                raise asyncio.CancelledError
            self.store.save_transcript(request.media, source=text.source, language=text.language, text=text.text,
                                       segments=text.segments, coverage=text.coverage, notes=text.notes)
        return Materials(metadata, text, self._frames(key))

    def _frames(self, key):
        frames = FrameSource(self.frames, key, self.cache_dir / 'frames' / key) if self.frames is not None else None
        return frames


def _cached_text(row, duration):
    return TextEvidence(row['source'], row['text'], row['segments'], row['coverage'], row['language'], row['notes'], duration)
