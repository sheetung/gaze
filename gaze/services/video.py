"""Analyze one source item without creating a viewing event, report or notification."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Callable

from ..config import LLMSettings, VisionSettings
from ..core.media import AnalysisRequest, Materials, MediaProvider, TextEvidence
from ..core.quality import timeline_mismatch
from ..llm.client import LLMClient, LLMError
from ..progress import progress_stage
from ..summarize.video import VideoResult, VideoSummarizer
from ..vision.sampler import VisualResult, analyze_media_frames


@dataclass
class AnalysisResult:
    materials: Materials
    visual: VisualResult
    digest: VideoResult


def _check_upstream(llm):
    if getattr(llm, 'upstream_blocked', False):
        raise LLMError('上游模型服务暂时不可用（连续失败已暂停调用），已完成条目已保存；稍后点「生成」可继续补跑',
                       safe='上游模型服务暂时不可用，已完成条目已保存，稍后可继续补跑')


class VideoAnalyzer:
    """Use one instance per batch to share visual failure state among its workers."""

    def __init__(self, models: LLMSettings, vision: VisionSettings, log: Callable,
                 describe_block: Callable[[str], str] = lambda _: '取帧来源不可用'):
        self.models = models
        self.vision = vision
        self.log = log
        self.describe_block = describe_block
        self.blocked = False
        self.model_failed = False

    def needs_visual(self, transcript: TextEvidence, fetcher) -> bool:
        if not self.vision.enabled or self.blocked or fetcher is None:
            return False
        probe = getattr(fetcher, 'unavailable_reason', None)
        reason = probe() if callable(probe) else None
        if reason:
            self.blocked = True
            self.log(f'视觉通道不可用，{self.describe_block(reason)}，本次跳过画面采样', '视觉', 'WARN')
            return False
        return (transcript.chars < self.vision.run_when_transcript_chars_below or
                0 < transcript.coverage < self.vision.run_when_subtitle_coverage_below)

    async def _visual(self, materials, watched, llm):
        source, text, meta = materials.frames, materials.transcript, materials.metadata
        if self.model_failed:
            return VisualResult(skipped_reason='视觉模型调用失败，本次已暂停采样')
        if not self.vision.enabled:
            return VisualResult(skipped_reason='视觉通道已关闭')
        if not source or not self.needs_visual(text, source.fetcher):
            return VisualResult(skipped_reason='视觉通道不可用' if self.blocked or not source else '')
        if not llm.has_vision:
            self.blocked = True
            self.log('未配置多模态模型，本次跳过画面采样', '视觉', 'WARN')
            return VisualResult(skipped_reason='未配置多模态模型')
        try:
            with progress_stage('视觉', self.log):
                return await analyze_media_frames(
                    llm=llm, settings=self.vision, media_key=source.key, title=meta.title,
                    up_name=meta.creator, duration=meta.duration, transcript=text, watched_seconds=watched,
                    frame_fetcher=source.fetcher, out_dir=source.directory,
                )
        except LLMError:
            if not self.model_failed:
                self.log('本次任务降级为文本总结，后续视频跳过画面采样', '视觉', 'WARN')
            self.model_failed = True
            return VisualResult(skipped_reason='视觉模型调用失败')

    async def analyze(self, request: AnalysisRequest, provider: MediaProvider, llm: LLMClient,
                      *, vocabulary: Callable | None = None, cancelled: Callable = lambda: False) -> AnalysisResult:
        _check_upstream(llm)
        materials = await provider.prepare(request)
        if cancelled():
            raise asyncio.CancelledError
        if materials.metadata.identity != request.media:
            raise ValueError('分析材料与请求的媒体标识不一致')
        text = materials.transcript
        reason = timeline_mismatch(text.segments, materials.metadata.duration)
        if reason:
            text = TextEvidence(notes=reason)
            materials = Materials(materials.metadata, text, materials.frames)
        if text.usable:
            label = {'cc': '人工字幕', 'ai': '自动字幕', 'asr': '语音识别', 'asr-local': '本地转写',
                     'asr-cloud': '云端转写', 'asr-bcut': '在线转写'}.get(text.source, '字幕')
            self.log(f'{label} {text.chars} 字（覆盖 {text.coverage:.0%}）', '字幕')
        else:
            if '字幕时间轴' in (text.notes or ''):
                self.log('字幕时间轴与视频不符，已丢弃错轨', '字幕', 'WARN')
            self.log('无可用字幕，使用标题和简介', '字幕', 'WARN')

        watched = request.watched_seconds or 0
        visual = await self._visual(materials, watched, llm)
        if cancelled():
            raise asyncio.CancelledError
        _check_upstream(llm)
        candidates = vocabulary() if vocabulary and getattr(llm.settings, 'api_key', '') else None
        self.log('开始生成单条总结', '总结')
        with progress_stage('总结', self.log):
            digest = await VideoSummarizer(llm, self.models).summarize(
                meta=materials.metadata.summary_fields(), transcript=text, visual=visual,
                watched_seconds=watched, vocab_candidates=candidates,
            )
        return AnalysisResult(materials, visual, digest)
