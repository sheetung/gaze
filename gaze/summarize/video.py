"""单视频总结管线。

做法分三个层次，兼顾质量与成本：

1. **分段提炼（map）**：长字幕按 ``chunk_chars`` 切块，每块提炼要点。短字幕直接跳过。
2. **汇总（reduce）**：把各段要点 + 视频元信息 +（可选）画面采样结论合成一句话概括、
   详细摘要、关键要点、标签、可执行清单。
3. **降级（fallback）**：完全拿不到正文时，用“标题 + 简介 + 标签 + 数据 + 画面”做
   浅层总结，并在字段里显式标记 ``evidence_quality=weak``，让日报能如实呈现。

所有提示词都要求“只依据给定材料、不臆测”，缺失信息就写缺失——宁可短，
也不要编。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Mapping, Sequence

from ..config import LLMSettings
from ..llm.client import LLMClient, Usage
from ..transcript.pipeline import Transcript
from ..vision.sampler import VisualResult
from .density import compute_density

CHUNK_SYSTEM = "你是严谨的中文内容提炼助手。只依据给定文本作答，不要补充文中没有的信息。"

CHUNK_PROMPT = """请提炼下面这段视频字幕讲了什么，只输出 JSON：

{{
  "points": ["要点1", "要点2"],
  "topics": ["涉及的主题词"],
  "numbers": ["文中出现的关键数字/结论（原样引用）"],
  "quotable": "这一段最值得记住的一句话（原文或接近原文，没有就写空字符串）"
}}

要求：points 3-6 条，每条不超过 40 字；不要评论，不要总结整段之外的内容。

# 字幕片段（第 {index}/{total} 段，共 {chars} 字）
{text}
"""

FINAL_SYSTEM = (
    "你是用户的知识管理助手，负责把用户看过的 B站视频整理成可回顾的笔记。"
    "只依据给定材料，不要臆测，不要写成营销文案。"
)

FINAL_PROMPT = """请基于文末提供的材料，为该视频写一份总结。

# 输出要求
只输出一个 JSON 对象：
{{
  "one_liner": "一句话说清这个视频讲了什么（40字内，不用“该视频”开头）",
  "summary": "详细摘要，Markdown，字数遵循文末目标字数要求，用小标题或分点组织，保留具体的数据、方法、结论",
  "key_points": ["最重要的3-6条结论，每条不超过50字"],
  "chapters": [{{"t": "mm:ss", "title": "这一段的主题（20字内）"}}],
  "tags": ["3-6个主题标签，尽量具体（如 大模型微调、前端工程化）"],
  "category": "归类：技术/知识/财经/生活/娱乐/游戏/其他",
  "quality_score": 5.0,
  "sentiment": "正面/中性/负面（视频内容基调）",
  "action_items": ["看完后我可以去做的事，没有就给空数组"],
  "evidence_quality": "strong（有完整字幕）/ medium（有部分字幕或画面）/ weak（只有标题简介）",
  "claims_to_verify": ["视频里提到但需要我自己核实的事实断言，没有就给空数组"]{taxonomy_field}
}}
{taxonomy_guide}
# 字段规则
- chapters：3-8 条，必须覆盖全片，第一条接近开头、最后一条接近结尾，t 用 mm:ss，例如 {{"t": "12:30", "title": "重排模型怎么选"}}。
- quality_score 为 0-10 的语义参考分（系统会与本地算法按 30% 权重融合），请按锚点打分，不要照抄示例：
  ≤3 闲聊/口水/情绪输出，几乎无可复用信息；4-6 有观点或结论但缺少具体数据、方法或步骤；7-10 含大量具体数据、方法或可直接照做的步骤。

# 视频信息
目标摘要字数：约 {target_chars} 字
标题：{title}
UP主：{up_name}
时长：{duration}
分区/标签：{tags}
简介：{desc}
我的观看情况：{watch_note}

# 字幕要点（按时间顺序）
{chunk_points}

# 带时间戳的字幕片段（用于定位章节，格式 [mm:ss] 内容）
{timeline}

# 画面采样结论
{visual}
"""

FALLBACK_PROMPT = """请诚实地总结下方视频（未拿到字幕，仅依据有限信息），明确说明信息有限。

# 输出要求
只输出一个紧凑 JSON 对象，摘要不超过 120 字。quality_score 按证据给 0 至 5 分，不要照抄示例。
{{
  "one_liner": "这个视频大概在讲什么（30字内）",
  "summary": "Markdown，说明依据是标题/简介或画面采样，能确定的信息有哪些、不确定的是什么",
  "key_points": ["能确认的2-4条信息"],
  "chapters": [],
  "tags": ["2-4个标签"],
  "category": "技术/知识/财经/生活/娱乐/游戏/其他",
  "quality_score": 2.0,
  "sentiment": "中性",
  "action_items": [],
  "evidence_quality": "weak",
  "claims_to_verify": []{taxonomy_field}
}}
{taxonomy_guide}
# 视频信息（{visual_part}）
标题：{title}
UP主：{up_name}
时长：{duration}
标签：{tags}
简介：{desc}
视频数据：{stat}
我看了大约：{watch_note}
{visual}
"""


@dataclass
class VideoResult:
    one_liner: str = ""
    summary: str = ""
    key_points: list[str] = field(default_factory=list)
    chapters: list[dict[str, Any]] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    category: str = ""
    quality_score: float | None = None
    sentiment: str = ""
    action_items: list[str] = field(default_factory=list)
    evidence_quality: str = "weak"
    claims_to_verify: list[str] = field(default_factory=list)
    ads: list[dict[str, Any]] = field(default_factory=list)
    visual: dict[str, Any] = field(default_factory=dict)
    transcript_source: str = "none"
    transcript_chars: int = 0
    token_usage: dict[str, int] = field(default_factory=dict)
    taxonomy_raw: dict[str, Any] = field(default_factory=dict)
    status: str = "done"
    error: str = ""

    def to_store(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "one_liner": self.one_liner,
            "summary": self.summary,
            "key_points": self.key_points,
            "chapters": self.chapters,
            "tags": self.tags,
            "category": self.category,
            "quality_score": self.quality_score,
            "sentiment": self.sentiment,
            "action_items": self.action_items,
            "ads": self.ads,
            "visual": {**self.visual, "evidence_quality": self.evidence_quality},
            "token_usage": self.token_usage,
            "error": self.error,
        }


def build_timeline(transcript: Transcript, *, bin_sec: int = 90,
                   max_lines: int = 60) -> str:
    """把带时间戳的字幕压成 ``[mm:ss] 内容`` 的行，供模型定位章节。"""
    segments = transcript.segments or []
    if not segments:
        return "（无带时间戳的字幕，章节可留空）"

    buckets: dict[int, list[str]] = {}
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        try:
            start = float(seg.get("start") or 0.0)
        except (TypeError, ValueError):
            continue
        key = int(start // bin_sec)
        buckets.setdefault(key, []).append(text)

    lines = []
    for key in sorted(buckets):
        content = "".join(buckets[key])[:160]
        lines.append(f"[{_mmss(key * bin_sec)}] {content}")
    if len(lines) > max_lines:
        step = len(lines) / max_lines
        lines = [lines[int(i * step)] for i in range(max_lines)]
    if segments:
        try:
            last = max(float(s.get("start") or 0) for s in segments)
            lines.append(f"[{_mmss(last)}] （视频结束）")
        except (TypeError, ValueError):
            pass
    return "\n".join(lines)


def _parse_chapters(raw: Any, duration: int) -> list[dict[str, Any]]:
    """把模型返回的章节规整成 [{start: 秒, label: mm:ss, title}]。"""
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[int] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        stamp = item.get("t") or item.get("time") or item.get("ts") or ""
        seconds = _parse_stamp(stamp)
        if seconds is None or not title:
            continue
        if duration and seconds > duration + 5:
            continue
        if seconds in seen:
            continue
        seen.add(seconds)
        out.append({"start": int(seconds), "label": _mmss(seconds), "title": title[:40]})
    out.sort(key=lambda x: x["start"])
    return out[:15]


def _parse_stamp(value: Any) -> float | None:
    """支持 12:30 / 1:02:03 / 750 / 12:30.5。"""
    text = str(value or "").strip()
    if not text:
        return None
    try:
        if ":" not in text:
            return float(text)
        parts = [p for p in text.split(":") if p != ""]
        seconds = 0.0
        for part in parts:
            seconds = seconds * 60 + float(part)
        return seconds
    except (TypeError, ValueError):
        return None


def split_chunks(text: str, chunk_chars: int, overlap: int) -> list[str]:
    """按句号/换行切分，尽量不把一句话切断。"""
    text = (text or "").strip()
    if len(text) <= chunk_chars:
        return [text] if text else []
    sentences = re.split(r"(?<=[。！？!?\n；;])", text)
    chunks: list[str] = []
    buf = ""
    for sentence in sentences:
        if not sentence:
            continue
        if len(buf) + len(sentence) > chunk_chars and buf:
            chunks.append(buf)
            buf = buf[-overlap:] if overlap else ""
        buf += sentence
    if buf.strip():
        chunks.append(buf)
    return chunks


def _mmss(seconds: int) -> str:
    total = max(0, int(seconds))
    return f"{total // 60}:{total % 60:02d}"


def _fmt_ts(seconds: float) -> str:
    return _mmss(int(seconds))


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else text[:limit] + "…"


def build_timestamped_text(
    transcript: Transcript, *, interval_sec: int = 60, limit: int = 0
) -> str:
    """将字幕内联插入 ``[mm:ss]`` 时间标记，避免短字幕与 timeline 重复发送两遍。"""
    segments = transcript.segments or []
    if not segments:
        text = (transcript.text or "").strip()
        return _clip(text, limit) if limit > 0 else text

    step = max(1, int(interval_sec))
    parts: list[str] = []
    next_mark = 0
    for seg in segments:
        text = (seg.get("text") or "").strip()
        if not text:
            continue
        try:
            start = float(seg.get("start") or 0.0)
        except (TypeError, ValueError):
            start = 0.0
        if start >= next_mark or not parts:
            parts.append(f"[{_mmss(int(start))}] {text}")
            next_mark = (int(start // step) + 1) * step
        else:
            parts.append(text)

    combined = " ".join(parts).strip() if parts else (transcript.text or "").strip()
    if not combined:
        return ""
    return _clip(combined, limit) if limit > 0 else combined


def _dynamic_target_chars(duration_sec: int, base_target: int) -> int:
    """按视频时长动态收缩输出字数预算，减少短/中视频的无效输出 token。"""
    base = max(200, int(base_target))
    if duration_sec <= 0:
        return base
    if duration_sec < 300:
        return min(base, 350)
    if duration_sec < 1200:
        return min(base, 700)
    return base


def _taxonomy_prompt_parts(
    vocab_candidates: Mapping[str, Sequence[str]] | None,
) -> tuple[str, str]:
    """构造内联打标的静态 schema 字段与词表指引（与前缀缓存兼容）。"""
    if not vocab_candidates:
        return "", ""
    field_line = (
        ',\n  "taxonomy": {"domain": "领域词", "format": "形态词", '
        '"intent": "用途词", "depth": "深度词", '
        '"topics": ["细分主题1", "细分主题2"], "confidence": 0.8}'
    )
    guide = (
        "\n# 打标词表（taxonomy 各维度优先复用已有词，值用中文词本身）\n"
        f"- 领域：{'、'.join(vocab_candidates.get('domain') or []) or '（请自行起词）'}\n"
        f"- 形态：{'、'.join(vocab_candidates.get('format') or []) or '（请自行起词）'}\n"
        f"- 用途：{'、'.join(vocab_candidates.get('intent') or []) or '（请自行起词）'}\n"
        f"- 深度：{'、'.join(vocab_candidates.get('depth') or []) or '（请自行起词）'}\n"
        "- topics：3-5 个具体细分主题词。\n"
    )
    return field_line, guide


class VideoSummarizer:
    def __init__(self, llm: LLMClient, settings: LLMSettings):
        self.llm = llm
        self.settings = settings

    async def summarize(
        self,
        *,
        meta: dict[str, Any],
        transcript: Transcript,
        visual: VisualResult | None = None,
        watched_seconds: int = 0,
        vocab_candidates: Mapping[str, Sequence[str]] | None = None,
    ) -> VideoResult:
        # 本视频自己的用量 = 本次涉及的各次 LLMResponse.usage 之和。
        # 不再用「全局差值」：并发处理多个视频时，差值会把别的视频的用量算进来。
        usage_total = Usage()
        visual = visual or VisualResult()
        duration_sec = int(meta.get("duration") or 0)
        target_chars = _dynamic_target_chars(
            duration_sec, self.settings.summary_target_chars
        )
        tax_field, tax_guide = _taxonomy_prompt_parts(vocab_candidates)
        tags = "、".join(meta.get("tags") or []) or meta.get("category") or "无"
        watch_note = (
            f"看了约 {_mmss(watched_seconds)}（视频总长 {_mmss(duration_sec)}）"
            if watched_seconds
            else "观看时长未知"
        )

        def _accumulate(response: Any) -> None:
            usage = getattr(response, "usage", None)
            if isinstance(usage, Usage):
                usage_total.add(usage)

        if transcript.usable:
            try:
                chunk_text, chunk_usage, used_map_reduce = await self._map_chunks(transcript)
                usage_total.add(chunk_usage)
                if used_map_reduce:
                    timeline_text = build_timeline(transcript)
                else:
                    inline_text = build_timestamped_text(
                        transcript, interval_sec=60, limit=self.settings.chunk_chars * 3
                    )
                    chunk_text = f"【全文约 {transcript.chars} 字】\n{inline_text}"
                    timeline_text = "（字幕正文已内置时间戳，请直接据此定位章节）"
                data, response = await self.llm.chat_json(
                    [
                        {"role": "system", "content": FINAL_SYSTEM},
                        {"role": "user", "content": FINAL_PROMPT.format(
                            taxonomy_field=tax_field,
                            taxonomy_guide=tax_guide,
                            title=meta.get("title") or "",
                            up_name=meta.get("up_name") or "",
                            duration=_mmss(duration_sec),
                            tags=tags,
                            desc=_clip(meta.get("desc") or "", 500) or "无",
                            watch_note=watch_note,
                            chunk_points=chunk_text,
                            timeline=timeline_text,
                            visual=visual.summary or "（未做画面采样）",
                            target_chars=target_chars,
                        )},
                    ],
                    model=self.settings.item_model,
                    max_tokens=self.settings.max_tokens,
                )
                _accumulate(response)
                result = self._from_json(
                    data, visual, duration=duration_sec
                )
                result.evidence_quality = result.evidence_quality or (
                    "strong" if transcript.coverage >= 0.6 else "medium"
                )
            except Exception as exc:
                _accumulate(exc)
                result = self._local_fallback(meta, transcript, visual, str(exc))
        else:
            try:
                data, response = await self.llm.chat_json(
                    [
                        {"role": "system", "content": FINAL_SYSTEM},
                        {"role": "user", "content": FALLBACK_PROMPT.format(
                            taxonomy_field=tax_field,
                            taxonomy_guide=tax_guide,
                            title=meta.get("title") or "",
                            up_name=meta.get("up_name") or "",
                            duration=_mmss(duration_sec),
                            tags=tags,
                            desc=_clip(meta.get("desc") or "", 400) or "无",
                            stat=_stat_line(meta.get("stat") or {}),
                            watch_note=watch_note,
                            visual=visual.summary or "（没有画面采样）",
                            visual_part="含画面采样" if visual.frames else "无画面采样",
                        )},
                    ],
                    model=self.settings.item_model,
                    max_tokens=min(self.settings.max_tokens, 2048),
                )
                _accumulate(response)
                result = self._from_json(
                    data, visual, duration=duration_sec
                )
                if not transcript.usable:
                    result.evidence_quality = "weak"
            except Exception as exc:
                _accumulate(exc)
                result = self._local_fallback(meta, transcript, visual, str(exc))

        result.transcript_source = transcript.source
        result.transcript_chars = transcript.chars
        result.token_usage = usage_total.as_dict()
        if result.status == "done":
            density = compute_density(
                text=transcript.text or "",
                duration_sec=duration_sec,
                key_points=result.key_points,
                action_items=result.action_items,
                chapters=result.chapters,
                ads=result.ads,
                evidence_quality=result.evidence_quality,
                llm_score=result.quality_score,
            )
            result.quality_score = density["score"]
            result.visual["density"] = density
        if not result.tags:
            result.tags = [t for t in (meta.get("tags") or [])][:5]
        return result

    # ------------------------------------------------------------------ map
    async def _map_chunks(self, transcript: Transcript) -> tuple[str, Usage, bool]:
        """分段提炼，返回 (拼接后的要点文本, 本阶段累计用量, 是否执行了分段map)。"""
        chunks = split_chunks(
            transcript.text, self.settings.chunk_chars, self.settings.chunk_overlap
        )
        if len(chunks) <= 1:
            text = chunks[0] if chunks else ""
            return (
                f"【全文约 {len(text)} 字】\n{_clip(text, self.settings.chunk_chars * 3)}",
                Usage(),
                False,
            )

        # 长视频：分段提炼。最多处理 12 段，防止超长直播回放烧钱
        if len(chunks) > 12:
            stride = len(chunks) / 12
            chunks = [chunks[int(i * stride)] for i in range(12)]

        import asyncio

        async def one(index: int, chunk: str) -> tuple[str, Usage]:
            if len(chunk) < 400:
                return f"[第{index + 1}段]\n{chunk}", Usage()
            try:
                data, response = await self.llm.chat_json(
                    [
                        {"role": "system", "content": CHUNK_SYSTEM},
                        {"role": "user", "content": CHUNK_PROMPT.format(
                            index=index + 1, total=len(chunks), chars=len(chunk), text=chunk,
                        )},
                    ],
                    model=self.settings.item_model,
                    max_tokens=900,
                )
            except Exception as exc:
                return f"[第{index + 1}段]\n{_clip(chunk, 1200)}", getattr(exc, 'usage', None) or Usage()
            chunk_usage = getattr(response, "usage", None)
            usage = chunk_usage if isinstance(chunk_usage, Usage) else Usage()
            points = data.get("points") or [] if isinstance(data, dict) else []
            topics = data.get("topics") or [] if isinstance(data, dict) else []
            quotable = (data.get("quotable") or "") if isinstance(data, dict) else ""
            lines = [f"[第{index + 1}段]"]
            lines += [f"- {p}" for p in points if p]
            if topics:
                lines.append(f"- 主题：{'、'.join(str(t) for t in topics[:6])}")
            if quotable:
                lines.append(f"- 金句：{quotable}")
            return "\n".join(lines), usage

        gathered = await asyncio.gather(*(one(i, c) for i, c in enumerate(chunks)))
        total = Usage()
        parts: list[str] = []
        for text, usage in gathered:
            parts.append(text)
            total.add(usage)
        return "\n\n".join(parts), total, True

    # ------------------------------------------------------------------ 解析
    def _from_json(self, data: Any, visual: VisualResult,
                   duration: int = 0) -> VideoResult:
        if not isinstance(data, dict):
            raise ValueError("模型返回不是 JSON 对象")
        score = data.get("quality_score")
        try:
            score_v = float(score) if score is not None else None
        except (TypeError, ValueError):
            score_v = None
        raw_tax = data.get("taxonomy")
        taxonomy_raw = dict(raw_tax) if isinstance(raw_tax, dict) else {}
        return VideoResult(
            one_liner=str(data.get("one_liner") or "").strip(),
            summary=str(data.get("summary") or "").strip(),
            key_points=_str_list(data.get("key_points")),
            chapters=_parse_chapters(data.get("chapters"), duration),
            tags=_str_list(data.get("tags")),
            category=str(data.get("category") or "").strip(),
            quality_score=score_v,
            sentiment=str(data.get("sentiment") or "").strip(),
            action_items=_str_list(data.get("action_items")),
            evidence_quality=str(data.get("evidence_quality") or "").strip() or "medium",
            claims_to_verify=_str_list(data.get("claims_to_verify")),
            ads=list(visual.ads),
            taxonomy_raw=taxonomy_raw,
            visual={
                "overall": visual.overall,
                "frame_count": len(visual.frames),
                "skipped_reason": visual.skipped_reason,
                "frames": [f.as_dict() for f in visual.frames],
            },
        )

    def _local_fallback(
        self, meta: dict[str, Any], transcript: Transcript, visual: VisualResult, error: str
    ) -> VideoResult:
        """模型调用彻底失败时，至少保留可读的信息，不产出空条目。"""
        head = transcript.text[:600] if transcript.text else ""
        points = [visual.summary] if visual.summary else []
        return VideoResult(
            one_liner=_clip(meta.get("title") or "", 40),
            summary=(f"**摘要生成失败**（{error}）。\n\n" + (f"字幕节选：{head}" if head else "无字幕可参考。")),
            key_points=points,
            tags=_str_list(meta.get("tags"))[:5],
            category=meta.get("category") or "",
            quality_score=None,
            sentiment="",
            evidence_quality="weak",
            visual={"overall": visual.overall, "frame_count": len(visual.frames),
                    "skipped_reason": visual.skipped_reason},
            status="partial",
            error=error,
        )


def _str_list(value: Any) -> list[str]:
    if not value:
        return []
    if isinstance(value, str):
        return [value.strip()] if value.strip() else []
    return [str(v).strip() for v in value if str(v).strip()]


def _stat_line(stat: dict[str, Any]) -> str:
    parts = []
    mapping = {"view": "播放", "like": "点赞", "favorite": "收藏", "coin": "投币",
               "reply": "评论", "danmaku": "弹幕"}
    for key, label in mapping.items():
        value = stat.get(key)
        if value:
            parts.append(f"{label}{_human_num(value)}")
    return "，".join(parts) or "无"


def _human_num(value: Any) -> str:
    try:
        num = int(value)
    except (TypeError, ValueError):
        return str(value)
    if num >= 100_000_000:
        return f"{num / 100_000_000:.1f}亿"
    if num >= 10_000:
        return f"{num / 10_000:.1f}万"
    return str(num)
