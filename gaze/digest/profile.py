"""个人画像：把逐条视频的主题标签聚合成「你是个什么样的观众」。

聚合口径
--------
* **按观看时长加权**，不是按条数。刷 10 条 30 秒的短视频，不应该比认真看
  1 小时教程更能代表你的兴趣。
* 时长拿不到时退化为按条数计权（并标记 ``weight_mode``）。
* 「学 vs 玩」按 ``intent`` 划分：learn/decide/info 算学习，relax/inspire 算放松。
* 趋势对比用**占比**而不是绝对值，否则「这周看得多」会被误读成「这周更爱看某类」。

不需要 LLM：全部由本地统计生成，所以没配 Key 也能看到画像。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Iterable, Sequence
from zoneinfo import ZoneInfo

from ..taxonomy import (
    DEPTH_LABEL,
    DOMAIN_COLOR,
    DOMAIN_LABEL,
    DOMAINS,
    FORMAT_LABEL,
    INTENT_LABEL,
    LEISURE_INTENTS,
    LEARNING_INTENTS,
)


def _watched_seconds(row: dict[str, Any]) -> int:
    video_time = row.get("video_time") or 0
    if video_time > 0:
        duration = row.get("duration") or 0
        return min(video_time, duration) if duration else video_time
    progress = row.get("progress") or 0
    if progress > 0:
        duration = row.get("duration") or 0
        return min(progress, duration) if duration else progress
    return 0


@dataclass
class Bucket:
    key: str
    label: str
    minutes: float = 0.0
    count: int = 0
    share: float = 0.0
    color: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"key": self.key, "label": self.label, "minutes": round(self.minutes, 1),
                "count": self.count, "share": round(self.share, 4), "color": self.color}


@dataclass
class Profile:
    days: int = 0              # 统计窗口长度（期望值）
    days_with_data: int = 0    # 实际有观看记录的天数
    first_date: str = ""       # 窗口内第一条记录的日期
    last_date: str = ""        # 窗口内最后一条记录的日期
    date_from: str = ""
    date_to: str = ""
    videos: int = 0
    minutes: float = 0.0
    weight_mode: str = "minutes"
    by_domain: list[Bucket] = field(default_factory=list)
    by_format: list[Bucket] = field(default_factory=list)
    by_intent: list[Bucket] = field(default_factory=list)
    by_depth: list[Bucket] = field(default_factory=list)
    top_topics: list[dict[str, Any]] = field(default_factory=list)
    learning_share: float = 0.0
    leisure_share: float = 0.0
    hourly: dict[str, float] = field(default_factory=dict)
    peak_hours: list[str] = field(default_factory=list)
    top_ups: list[dict[str, Any]] = field(default_factory=list)
    trends: list[dict[str, Any]] = field(default_factory=list)
    untagged: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "days": self.days, "days_with_data": self.days_with_data,
            "first_date": self.first_date, "last_date": self.last_date,
            "date_from": self.date_from, "date_to": self.date_to,
            "videos": self.videos, "minutes": round(self.minutes, 1),
            "weight_mode": self.weight_mode,
            "by_domain": [b.as_dict() for b in self.by_domain],
            "by_format": [b.as_dict() for b in self.by_format],
            "by_intent": [b.as_dict() for b in self.by_intent],
            "by_depth": [b.as_dict() for b in self.by_depth],
            "top_topics": self.top_topics,
            "learning_share": self.learning_share,
            "leisure_share": self.leisure_share,
            "hourly": self.hourly,
            "peak_hours": self.peak_hours,
            "top_ups": self.top_ups,
            "trends": self.trends,
            "untagged": self.untagged,
        }


def build_profile(
    rows: Sequence[dict[str, Any]],
    *,
    tz: ZoneInfo,
    days: int,
    date_from: str,
    date_to: str,
    prev_rows: Sequence[dict[str, Any]] | None = None,
    top_ups: Sequence[dict[str, Any]] | None = None,
) -> Profile:
    profile = Profile(days=days, date_from=date_from, date_to=date_to)
    if not rows:
        return profile

    total_seconds = sum(_watched_seconds(r) for r in rows)
    use_minutes = total_seconds > 0
    profile.weight_mode = "minutes" if use_minutes else "count"
    profile.videos = len({r["bvid"] for r in rows})

    # 实际有记录的天数：画像的样本量，比「窗口打开多久」重要得多
    covered = sorted({r.get("date") for r in rows if r.get("date")})
    profile.days_with_data = len(covered)
    if covered:
        profile.first_date = covered[0]
        profile.last_date = covered[-1]

    def weight(row: dict[str, Any]) -> float:
        return (_watched_seconds(row) / 60.0) if use_minutes else 1.0

    profile.minutes = total_seconds / 60.0

    def aggregate(field_name: str, labels: dict[str, str],
                  colors: dict[str, str] | None = None) -> list[Bucket]:
        buckets: dict[str, Bucket] = {}
        for row in rows:
            key = row.get(field_name) or "other"
            bucket = buckets.get(key)
            if bucket is None:
                bucket = Bucket(key=key, label=labels.get(key, key))
                if colors:
                    bucket.color = colors.get(key, "")
                buckets[key] = bucket
            bucket.minutes += weight(row)
            bucket.count += 1
        total = sum(b.minutes for b in buckets.values()) or 1.0
        for bucket in buckets.values():
            bucket.share = bucket.minutes / total
        return sorted(buckets.values(), key=lambda b: -b.minutes)

    profile.by_domain = aggregate("domain", DOMAIN_LABEL, DOMAIN_COLOR)
    profile.by_format = aggregate("format", FORMAT_LABEL)
    profile.by_intent = aggregate("intent", INTENT_LABEL)
    profile.by_depth = aggregate("depth", DEPTH_LABEL)

    # 学 vs 玩
    # 不在「放松」集合里的一律算学习侧——这样用户自定义的 intent 不会被丢掉
    learn = sum(weight(r) for r in rows if (r.get("intent") or "") not in LEISURE_INTENTS)
    leisure = sum(weight(r) for r in rows if (r.get("intent") or "") in LEISURE_INTENTS)
    denom = learn + leisure
    if denom > 0:
        profile.learning_share = round(learn / denom, 4)
        profile.leisure_share = round(leisure / denom, 4)

    # 细分主题
    topic_minutes: dict[str, float] = {}
    topic_count: dict[str, int] = {}
    for row in rows:
        seen: set[str] = set()
        for topic in row.get("topics") or []:
            name = str(topic).strip()
            if not name or name in seen:
                continue
            seen.add(name)
            topic_minutes[name] = topic_minutes.get(name, 0.0) + weight(row)
            topic_count[name] = topic_count.get(name, 0) + 1
    ordered = sorted(topic_minutes.items(), key=lambda kv: (-kv[1], -topic_count[kv[0]]))
    profile.top_topics = [
        {"topic": name, "minutes": round(minutes, 1), "count": topic_count[name]}
        for name, minutes in ordered[:30]
    ]

    # 时段偏好
    hour_minutes: dict[str, float] = {}
    for row in rows:
        ts = row.get("view_at") or 0
        if not ts:
            continue
        hour = datetime.fromtimestamp(ts, tz).strftime("%H")
        hour_minutes[hour] = hour_minutes.get(hour, 0.0) + weight(row)
    profile.hourly = {k: round(v, 1) for k, v in sorted(hour_minutes.items())}
    if profile.hourly:
        profile.peak_hours = [
            f"{h}:00" for h, _ in sorted(profile.hourly.items(), key=lambda kv: -kv[1])[:3]
        ]

    # 未打标比例（数据质量指标，避免画像建立在残缺数据上还显得很确定）
    profile.untagged = sum(
        1 for r in rows
        if not r.get("domain") or r.get("domain") == "other"
    )

    if top_ups:
        profile.top_ups = list(top_ups)[:5]

    # 趋势：与上一个等长窗口比较各领域占比
    if prev_rows:
        prev_total = sum(weight(r) for r in prev_rows) or 1.0
        prev_share: dict[str, float] = {}
        for row in prev_rows:
            key = row.get("domain") or "other"
            prev_share[key] = prev_share.get(key, 0.0) + weight(row) / prev_total
        cur_share = {b.key: b.share for b in profile.by_domain}
        merged = set(cur_share) | set(prev_share)
        trends = []
        for key in merged:
            cur = cur_share.get(key, 0.0)
            prev = prev_share.get(key, 0.0)
            delta = cur - prev
            if abs(delta) < 0.03:
                continue
            trends.append({
                "domain": key, "label": DOMAIN_LABEL.get(key, key),
                "color": DOMAIN_COLOR.get(key, ""),
                "recent": round(cur, 4), "previous": round(prev, 4),
                "delta": round(delta, 4),
                "direction": "up" if delta > 0 else "down",
            })
        profile.trends = sorted(trends, key=lambda t: -abs(t["delta"]))[:6]

    return profile


# --------------------------------------------------------------- 文字画像
def render_narrative(profile: Profile) -> str:
    """把画像写成一段可读的中文说明（确定性生成，不依赖 LLM）。"""
    if not profile.videos:
        return "还没有足够的数据形成画像。先跑几天日报再说。"

    parts: list[str] = []
    top = profile.by_domain[:3]
    if top:
        names = "、".join(f"**{b.label}**（{int(b.share * 100)}%）" for b in top)
        n_days = profile.days_with_data
        if n_days <= 1:
            lead = (
                f"目前只有 **{n_days} 天**留有观看记录（{profile.first_date or '—'}），"
                f"共 {profile.videos} 条视频、约 {int(profile.minutes)} 分钟。"
                f"统计窗口虽然设了 {profile.days} 天，但实际样本只有这一天，"
                "下面的结论只能算初步印象，还谈不上长期画像。"
            )
        else:
            lead = (
                f"统计窗口 {profile.days} 天里有 **{n_days} 天**留下记录"
                f"（{profile.first_date} ~ {profile.last_date}），"
                f"共 {profile.videos} 条视频、约 {int(profile.minutes)} 分钟。"
            )
        parts.append(lead + f"注意力主要分布在：{names}。")

    if profile.learning_share or profile.leisure_share:
        learn_pct = int(round(profile.learning_share * 100))
        play_pct = int(round(profile.leisure_share * 100))
        if learn_pct >= 65:
            tone = "整体偏「学习型」，你在用 B 站当工具而不是消遣"
        elif play_pct >= 65:
            tone = "整体偏「放松型」，B 站更像是你休息时的背景音"
        else:
            tone = "学与玩大致各半，属于典型的混合使用"
        parts.append(f"按用途划分：学习类约 {learn_pct}%、放松类约 {play_pct}%，{tone}。")

    fmt = profile.by_format[:2]
    if fmt:
        parts.append(
            "最常见的形态是" + "、".join(f"{b.label}" for b in fmt) +
            ("——说明你更愿意看「能直接拿来用」的内容。" if fmt[0].key in ("tutorial", "review", "course")
             else "。")
        )

    depth = {b.key: b.share for b in profile.by_depth}
    if depth:
        deep_pct = int(round(depth.get("deep", 0) * 100))
        skim_pct = int(round(depth.get("skim", 0) * 100))
        if deep_pct >= 40:
            parts.append(f"其中需要深度投入的内容占 {deep_pct}%，说明你愿意为长内容留时间。")
        elif skim_pct >= 60:
            parts.append(
                f"但有 {skim_pct}% 的时长花在「浅层内容」上，注意力被切得比较碎；"
                "深度内容的占比还有提升空间。"
            )

    if profile.top_topics:
        names = "、".join(t["topic"] for t in profile.top_topics[:6])
        parts.append(f"高频细分主题：{names}。")

    if profile.peak_hours:
        parts.append(f"你更常在 {'、'.join(profile.peak_hours)} 这些时段观看。")

    ups = [u for u in profile.top_ups if u.get("name")]
    if ups:
        parts.append("投入最多的是 " + "、".join(
            f"{u['name']}（{u.get('minutes')} 分钟）" for u in ups[:3]) + "。")

    for trend in profile.trends[:2]:
        arrow = "上升" if trend["direction"] == "up" else "下降"
        parts.append(
            f"与上一个 {profile.days} 天相比，**{trend['label']}** 的占比{arrow}了 "
            f"{abs(int(trend['delta'] * 100))} 个百分点。"
        )

    if profile.untagged:
        parts.append(
            f"> 注：{profile.untagged} 条记录尚未打标（多为无字幕视频），"
            "这部分未计入领域分布，画像可能略偏向有字幕的内容。"
        )

    return "\n\n".join(parts)


def previous_window(date_from: str, days: int, tz: ZoneInfo) -> tuple[str, str]:
    """给定窗口，返回紧邻的上一个等长窗口的 (from, to)。"""
    start = datetime.strptime(date_from, "%Y-%m-%d")
    prev_to = (start - timedelta(days=1)).strftime("%Y-%m-%d")
    prev_from = (start - timedelta(days=days)).strftime("%Y-%m-%d")
    return prev_from, prev_to


def window_dates(date_to: str, days: int) -> list[str]:
    end = datetime.strptime(date_to, "%Y-%m-%d")
    return [(end - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(days - 1, -1, -1)]


def domain_options() -> list[dict[str, str]]:
    return [{"key": k, "label": zh, "color": c} for k, zh, c in DOMAINS]


def all_vocab() -> dict[str, Any]:
    return {
        "domains": domain_options(),
        "formats": [{"key": k, "label": v} for k, v in FORMAT_LABEL.items()],
        "intents": [{"key": k, "label": v} for k, v in INTENT_LABEL.items()],
        "depths": [{"key": k, "label": v} for k, v in DEPTH_LABEL.items()],
        "learning_intents": sorted(LEARNING_INTENTS),
        "leisure_intents": sorted(LEISURE_INTENTS),
    }
