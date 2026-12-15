"""当日整体分析：先算事实，再让模型做解读。

顺序很关键——**统计先算完并写进提示词**，模型只负责“解释这些数字意味着什么”。
这样日报里的时长、条数、分区分布、时段分布都可核对，不会被模型幻觉改数。
"""

from __future__ import annotations

import difflib
import re

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from typing import Any, Sequence
from zoneinfo import ZoneInfo
from datetime import datetime

from ..llm.client import LLMClient
from ..store import WatchEvent

OVERVIEW_SYSTEM = (
    "你是用户的学习教练与阅读分析师。基于给定的观看事实做客观分析，"
    "不要编造未提供的数字，语气平实，避免说教和夸张。"
)

OVERVIEW_PROMPT = """下面是用户 {date} 当天的 B站观看数据与每个视频的总结要点。

# 客观统计
{stats_json}

# 观看明细（按时间顺序，已含单视频总结）
{items}

# 任务
请输出一个 JSON 对象：
{{
  "overview_md": "Markdown 正文，字数随当天视频数量伸缩（≤5 条约 200-350 字，6-15 条约 350-550 字，更多约 500-700 字），内容少时宁短勿注水。结构：# 今日概览 → ## 内容主线（今天在看什么、串起来是什么）→ ## 值得记住的结论 → ## 时间与精力（观看时段、时长分布说明了什么）→ ## 明天可以更聪明地看（1-3条具体建议）",
  "themes": [{{"name": "主题名", "items": ["提到的视频短标题"], "insight": "这个主题下我收获了什么（60字内）"}}],
  "insights": [{{"type": "收获/疑问/提醒", "text": "一句话"}}],
  "highlights": [{{"title": "视频标题", "why": "为什么值得回看（40字内）"}}],
  "ads_note": "如果发现明显的推广/带货内容，说明是哪几个视频；没有就写空字符串"
}}

要求：
- themes 最多 4 个，每个最多引用 2 个短标题，必须基于明细，不要强行归类；
- insights 最多 3 条，每条不超过 40 字，ads_note 不超过 60 字；
- highlights 最多 3 个，没有值得一提的就给空数组；
- 不要罗列每条视频的简介，那是明细的活；你要做的是“跨视频的归纳”。
"""

OVERVIEW_RETRY = """请根据 {date} 的客观统计和视频简述写一份精简日报。
客观统计：{stats_json}
视频简述（标题、依据、内容）：
{items}

只返回一个紧凑的 JSON 对象，不要代码围栏或额外解释。
必填 overview_md，用 120 至 200 字归纳主要内容、时间分配和一条建议。无充分依据时说明局限。
themes、insights、highlights 各至多 1 项，没有依据可填 []。每个列表内的文字字段最多 25 字。
示例结构：{{"overview_md":"当日概览正文","themes":[{{"name":"主题","items":["短标题"],"insight":"收获"}}],"insights":[{{"type":"提醒","text":"提醒内容"}}],"highlights":[{{"title":"短标题","why":"理由"}}],"ads_note":""}}"""


@dataclass
class DayStats:
    date: str
    video_count: int = 0
    distinct_count: int = 0
    total_seconds: int = 0
    median_watch_seconds: float = 0.0
    completion_rate: float = 0.0
    categories: dict[str, int] = field(default_factory=dict)
    top_ups: list[dict[str, Any]] = field(default_factory=list)
    hourly: dict[str, int] = field(default_factory=dict)
    tags: dict[str, int] = field(default_factory=dict)
    evidence_mix: dict[str, int] = field(default_factory=dict)
    ads_count: int = 0
    first_view: str = ""
    last_view: str = ""
    longest_session_minutes: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "video_count": self.video_count,
            "distinct_videos": self.distinct_count,
            "total_minutes": round(self.total_seconds / 60, 1),
            "median_watch_minutes": round(self.median_watch_seconds / 60, 1),
            "completion_rate": self.completion_rate,
            "categories": self.categories,
            "top_ups": self.top_ups,
            "hourly_distribution": self.hourly,
            "top_tags": self.tags,
            "evidence_mix": self.evidence_mix,
            "ads_flagged": self.ads_count,
            "first_view": self.first_view,
            "last_view": self.last_view,
            "longest_session_minutes": self.longest_session_minutes,
        }


def compute_stats(
    events: Sequence[WatchEvent],
    digests: dict[str, dict[str, Any]],
    tz: ZoneInfo,
    date: str,
) -> DayStats:
    stats = DayStats(date=date)
    if not events:
        return stats
    stats.video_count = len(events)
    stats.distinct_count = len({ev.bvid for ev in events})
    stats.total_seconds = sum(ev.watched_seconds for ev in events)

    watched = [ev.watched_seconds for ev in events if ev.watched_seconds > 0]
    if watched:
        ordered = sorted(watched)
        mid = len(ordered) // 2
        stats.median_watch_seconds = (
            ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2
        )
    finished = sum(
        1 for ev in events
        if ev.duration and ev.watched_seconds >= ev.duration * 0.85
    )
    stats.completion_rate = round(finished / len(events), 3)

    cat_counter: Counter[str] = Counter()
    up_seconds: dict[str, int] = defaultdict(int)
    hour_counter: Counter[str] = Counter()
    tag_counter: Counter[str] = Counter()
    evidence_counter: Counter[str] = Counter()
    ads = 0
    for ev in events:
        digest = digests.get(ev.bvid) or {}
        cat_counter[digest.get("category") or "未分类"] += 1
        if ev.up_name:
            up_seconds[ev.up_name] += ev.watched_seconds
        hour = datetime.fromtimestamp(ev.view_at, tz).strftime("%H")
        hour_counter[f"{hour}:00"] += max(1, ev.watched_seconds // 60)
        for tag in digest.get("tags") or []:
            tag_counter[str(tag)] += 1
        eq = (digest.get("visual") or {}).get("evidence_quality")
        if eq:
            evidence_counter[str(eq)] += 1
        if digest.get("ads"):
            ads += 1

    stats.categories = dict(cat_counter.most_common())
    stats.top_ups = [
        {"name": name, "minutes": round(sec / 60, 1)}
        for name, sec in sorted(up_seconds.items(), key=lambda kv: -kv[1])[:5]
    ]
    stats.hourly = dict(sorted(hour_counter.items(), key=lambda kv: int(kv[0].split(":")[0])))
    stats.tags = dict(tag_counter.most_common(15))
    stats.evidence_mix = dict(evidence_counter)
    stats.ads_count = ads

    stamps = sorted(ev.view_at for ev in events)
    stats.first_view = datetime.fromtimestamp(stamps[0], tz).strftime("%H:%M")
    stats.last_view = datetime.fromtimestamp(stamps[-1], tz).strftime("%H:%M")
    ordered = sorted(events, key=lambda e: e.view_at)
    stats.longest_session_minutes = _longest_session_minutes(
        [e.view_at for e in ordered], [e.watched_seconds for e in ordered]
    )
    return stats


def _longest_session_minutes(
    stamps: Sequence[int], durations: Sequence[int] | None = None, gap: int = 1800
) -> int:
    """把相邻观看间隔 >30min 视为新的“session”，返回最长一段的实际观看时长（分钟）。

    统计口径是“这段时间里看进去了多少分钟”而不是“从第一个到最后一个点跨了多久”：
    用 ``观看时长`` 累加，跨度为 0 的单条视频也能得到它自己的时长，
    不会出现“最长连续观看 0 分钟”。
    """
    if not stamps:
        return 0
    durations = list(durations or [0] * len(stamps))
    best = 0
    current = 0
    prev: int | None = None
    for ts, dur in zip(stamps, durations):
        if prev is not None and ts - prev > gap:
            best = max(best, current)
            current = 0
        current += dur
        prev = ts
    best = max(best, current)
    return round(best / 60)


def build_items_payload(
    events: Sequence[WatchEvent],
    digests: dict[str, dict[str, Any]],
    metas: dict[str, dict[str, Any]],
    limit: int = 60,
) -> list[dict[str, Any]]:
    items = []
    for ev in events[:limit]:
        digest = digests.get(ev.bvid) or {}
        meta = metas.get(ev.bvid) or {}
        items.append({
            "title": ev.title or meta.get("title") or ev.bvid,
            "up": ev.up_name or meta.get("up_name") or "",
            "minutes": round(ev.watched_seconds / 60, 1),
            "one_liner": digest.get("one_liner") or "",
            "key_points": (digest.get("key_points") or [])[:4],
            "tags": digest.get("tags") or [],
            "category": digest.get("category") or "",
            "evidence": (digest.get("visual") or {}).get("evidence_quality") or "unknown",
        })
    return merge_series(items)


_EPISODE_PAT = re.compile(
    r"(第[一二三四五六七八九十百零\d]+[讲集期课节部]|EP?\s*\d+|P\s*\d+|"
    r"part\s*\d+|上集|下集|合集)",
    re.IGNORECASE,
)


def _title_signature(title: str) -> str:
    """去掉集数、括号与标点，留下标题主干用于相似度比较。"""
    text = _EPISODE_PAT.sub("", title or "")
    text = re.sub(r"[【】\[\]（）()「」《》<>·、,，.。!！?？:：;；\-—_/\\|\s]", "", text)
    return text[:30]


def merge_series(items: Sequence[dict[str, Any]], *,
                 threshold: float = 0.6) -> list[dict[str, Any]]:
    """把同一 UP 主、标题高度相似的多条合并为一条，减少重复阅读。"""
    groups: list[list[dict[str, Any]]] = []
    index_of: dict[int, int] = {}

    for pos, item in enumerate(items):
        sig = _title_signature(item.get("title") or "")
        up = item.get("up") or ""
        target: int | None = None
        if sig and up:
            for gi, group in enumerate(groups):
                head = group[0]
                if (head.get("up") or "") != up:
                    continue
                head_sig = _title_signature(head.get("title") or "")
                if not head_sig:
                    continue
                ratio = difflib.SequenceMatcher(None, sig, head_sig).ratio()
                common = 0
                for a, b in zip(sig, head_sig):
                    if a != b:
                        break
                    common += 1
                if ratio >= threshold or common >= 6:
                    target = gi
                    break
        if target is None:
            groups.append([item])
            index_of[pos] = len(groups) - 1
        else:
            groups[target].append(item)

    merged: list[dict[str, Any]] = []
    for group in groups:
        if len(group) == 1:
            merged.append(group[0])
            continue
        base = dict(group[0])
        base["episodes"] = len(group)
        base["series_titles"] = [g.get("title") or "" for g in group][:10]
        base["minutes"] = round(sum(float(g.get("minutes") or 0) for g in group), 1)
        base["one_liner"] = next((g["one_liner"] for g in group if g.get("one_liner")), "")
        tags: list[str] = []
        for g in group:
            for tag in g.get("tags") or []:
                if tag not in tags:
                    tags.append(tag)
        base["tags"] = tags[:8]
        base["title"] = f"{base.get('title') or ''}（系列 {len(group)} 集）"
        merged.append(base)
    return merged


@dataclass
class DailyAnalysis:
    overview_md: str = ""
    themes: list[dict[str, Any]] = field(default_factory=list)
    insights: list[dict[str, Any]] = field(default_factory=list)
    highlights: list[dict[str, Any]] = field(default_factory=list)
    ads_note: str = ""
    trends: dict[str, Any] = field(default_factory=dict)
    token_usage: dict[str, int] = field(default_factory=dict)
    error: str = ""


class DailyAnalyzer:
    def __init__(self, llm: LLMClient):
        self.llm = llm

    async def analyze(
        self,
        *,
        date: str,
        stats: DayStats,
        items: list[dict[str, Any]],
        model: str | None = None,
        max_tokens: int | None = None,
    ) -> DailyAnalysis:
        before = self.llm.usage.total
        result = DailyAnalysis()
        if not items:
            result.overview_md = "今天没有观看记录。"
            return result

        try:
            stats_json = json.dumps(stats.as_dict(), ensure_ascii=False, separators=(',', ':'))
            brief = '\n'.join(f"{idx}. {item['title'][:60]}｜{item['evidence']}｜{item['one_liner'][:80]}"
                              for idx, item in enumerate(items, 1))
            data, _ = await self.llm.chat_json(
                [
                    {"role": "system", "content": OVERVIEW_SYSTEM},
                    {"role": "user", "content": OVERVIEW_PROMPT.format(
                        date=date,
                        stats_json=stats_json,
                        items=_compact_items(items),
                    )},
                ],
                model=model,
                max_tokens=max_tokens,
                required_text='overview_md',
                repair_prompt=OVERVIEW_RETRY.format(date=date, stats_json=stats_json, items=brief),
            )
            if isinstance(data, dict):
                result.overview_md = str(data.get("overview_md") or "")
                result.themes = _dict_list(data.get("themes"))
                result.insights = _dict_list(data.get("insights"))
                result.highlights = _dict_list(data.get("highlights"))
                result.ads_note = str(data.get("ads_note") or "")
        except Exception as exc:
            result.error = f"整体分析生成失败：{exc}"
            result.overview_md = _stats_fallback_md(stats)

        result.token_usage = {"total_tokens": self.llm.usage.total - before}
        return result


def _compact_items(items: list[dict[str, Any]]) -> str:
    lines = []
    for idx, item in enumerate(items, 1):
        lines.append(
            f"{idx}. {item['title']}｜UP: {item['up']}｜观看 {item['minutes']} 分钟｜"
            f"分区 {item['category'] or '未知'}｜依据 {item['evidence']}\n"
            f"   一句话：{item['one_liner']}\n"
            f"   要点：{'；'.join(item['key_points']) or '无'}\n"
            f"   标签：{'、'.join(item['tags']) or '无'}"
        )
    return "\n".join(lines)


def _stats_fallback_md(stats: DayStats) -> str:
    cats = "、".join(f"{k}({v})" for k, v in list(stats.categories.items())[:5]) or "无"
    ups = "、".join(f"{u['name']}({u['minutes']}分钟)" for u in stats.top_ups) or "无"
    return (
        f"## 今日概览\n\n"
        f"- 观看 {stats.video_count} 条，去重 {stats.distinct_count} 条，"
        f"累计约 {stats.total_seconds // 60} 分钟\n"
        f"- 完播率 {stats.completion_rate:.0%}，单条中位观看 "
        f"{stats.median_watch_seconds / 60:.1f} 分钟\n"
        f"- 时段：{stats.first_view} – {stats.last_view}，最长连续 {stats.longest_session_minutes} 分钟\n"
        f"- 主要分区：{cats}\n"
        f"- 投入最多的 UP：{ups}\n\n"
        f"> 整体分析未能生成（模型调用失败），以上为本地统计结果。\n"
    )


def _dict_list(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, dict)]


def _str_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(v) for v in value if str(v).strip()]
