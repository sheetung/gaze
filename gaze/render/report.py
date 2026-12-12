"""日报渲染：Markdown（可归档到笔记）+ HTML（自包含单文件）。

HTML 不依赖任何 CDN/Tailwind：一个文件双击就能看，离线、可邮件转发、
可直接丢进 Obsidian 附件目录。
"""

from __future__ import annotations

import base64
import html
import json
import mimetypes
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence
from zoneinfo import ZoneInfo

from ..store import WatchEvent
from ..taxonomy import DOMAIN_LABEL, FORMAT_LABEL, INTENT_LABEL

WATCH_ESTIMATE_NOTE = (
    "观看时长根据 B 站历史记录的播放进度估算，不是实际播放计时；无可用进度按 0 计。"
    "估算完播率以所有纳入统计的条目为分母，片长已知且进度达到片长 85% 的条目计为完播。"
    "相邻记录间隔超过 30 分钟才分段，最长观看时段统计单段估算时长之和。"
)

EVIDENCE_LABEL = {
    "strong": "字幕完整",
    "medium": "部分字幕/画面",
    "weak": "仅标题简介",
    "unknown": "未知",
}


@dataclass
class ReportBundle:
    date: str
    stats: dict[str, Any]
    items: list[dict[str, Any]]
    analysis: dict[str, Any]
    generated_at: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "date": self.date,
            "generated_at": self.generated_at,
            "stats": self.stats,
            "items": self.items,
            "analysis": self.analysis,
        }


def build_bundle(
    *,
    date: str,
    stats: dict[str, Any],
    events: Sequence[WatchEvent],
    digests: dict[str, dict[str, Any]],
    metas: dict[str, dict[str, Any]],
    analysis: dict[str, Any],
    tz: ZoneInfo,
    cover_dir: Path | None = None,
    inline_thumbnails: bool = True,
    mask_creators: bool = False,
    tag_map: dict[str, dict[str, Any]] | None = None,
) -> ReportBundle:
    items: list[dict[str, Any]] = []
    tag_map = tag_map or {}
    for ev in events:
        digest = digests.get(ev.bvid) or {}
        meta = metas.get(ev.bvid) or {}
        tagrow = tag_map.get(ev.bvid) or {}
        up_name = ev.up_name or meta.get("up_name") or ""
        if mask_creators and up_name:
            up_name = up_name[:1] + "**"
        cover = ev.cover_url or meta.get("cover_url") or ""
        # 细分主题已经覆盖了的词，不再在「标签」里重复显示
        topics = list(tagrow.get("topics") or [])
        topic_set = {str(t).strip().lower() for t in topics}
        free_tags = [
            t for t in (digest.get("tags") or [])
            if str(t).strip() and str(t).strip().lower() not in topic_set
        ]
        thumb = ""
        if cover and inline_thumbnails and cover_dir is not None:
            thumb = _data_uri_for_cover(cover, cover_dir)
        items.append({
            "bvid": ev.bvid,
            "title": ev.title or meta.get("title") or ev.bvid,
            "up": up_name,
            "url": ev.url,
            "cover": cover,
            "thumb": thumb,
            "watched_at": datetime.fromtimestamp(ev.view_at, tz).strftime("%H:%M"),
            "watch_minutes": round(ev.watched_seconds / 60, 1),
            "duration_minutes": round((ev.duration or 0) / 60, 1),
            "completion": (
                round(ev.watched_seconds / ev.duration, 2)
                if ev.duration and ev.watched_seconds else 0.0
            ),
            "one_liner": digest.get("one_liner") or "",
            "summary": digest.get("summary") or "",
            "key_points": digest.get("key_points") or [],
            "chapters": digest.get("chapters") or [],
            "tags": free_tags,
            "category": digest.get("category") or "未分类",
            "quality_score": digest.get("quality_score"),
            "density": (digest.get("visual") or {}).get("density"),
            "action_items": digest.get("action_items") or [],
            "ads": digest.get("ads") or [],
            "evidence": (digest.get("visual") or {}).get("evidence_quality") or "unknown",
            "status": digest.get("status") or "pending",
            "error": digest.get("error") or "",
            "domain": tagrow.get("domain") or "",
            "domain_label": DOMAIN_LABEL.get(tagrow.get("domain") or "", ""),
            "format": tagrow.get("format") or "",
            "format_label": FORMAT_LABEL.get(tagrow.get("format") or "", ""),
            "intent": tagrow.get("intent") or "",
            "intent_label": INTENT_LABEL.get(tagrow.get("intent") or "", ""),
            "depth": tagrow.get("depth") or "",
            "topics": tagrow.get("topics") or [],
        })
    return ReportBundle(
        date=date,
        stats=stats,
        items=items,
        analysis=analysis,
        generated_at=datetime.now(tz).strftime("%Y-%m-%d %H:%M"),
    )


# ------------------------------------------------------------------ Markdown
def render_markdown(bundle: ReportBundle) -> str:
    s = bundle.stats
    a = bundle.analysis
    lines: list[str] = []
    lines.append(f"# B站观看日报 · {bundle.date}")
    lines.append("")
    total_min = round((s.get("total_minutes") or 0))
    lines.append(
        f"> {s.get('video_count', 0)} 条视频 · "
        f"去重 {s.get('distinct_videos', 0)} 个 · "
        f"约 {total_min} 分钟 · "
        f"时段 {s.get('first_view', '--:--')}–{s.get('last_view', '--:--')} · "
        f"生成于 {bundle.generated_at}"
    )
    lines.append("")

    if a.get("overview_md"):
        lines.append("## 整体分析")
        lines.append("")
        # 模型/样例给的分析自带 "# 今日概览"，这里降级到 ### 以免和日报标题冲突
        lines.append(_demote_headings(a["overview_md"].strip(), level=3))
        lines.append("")

    themes = a.get("themes") or []
    if themes:
        lines.append("### 今日主题")
        lines.append("")
        for theme in themes:
            name = theme.get("name") or "未命名主题"
            it = "、".join(str(x) for x in (theme.get("items") or []))
            lines.append(f"- **{name}**{'：' + it if it else ''}")
            if theme.get("insight"):
                lines.append(f"  - {theme['insight']}")
        lines.append("")

    insights = a.get("insights") or []
    if insights:
        lines.append("### 收获与提醒")
        lines.append("")
        for ins in insights:
            kind = ins.get("type") or "记录"
            lines.append(f"- `{kind}` {ins.get('text') or ''}")
        lines.append("")

    if a.get("ads_note"):
        lines.append("> ⚠️ 推广提示：" + a["ads_note"])
        lines.append("")

    failed_items = [it for it in bundle.items if it["status"] in ("failed", "partial")]
    if failed_items:
        bad_minutes = round(sum(it["watch_minutes"] for it in failed_items), 1)
        lines.append(
            f"> ⚠️ 覆盖提示：{len(failed_items)} 条视频（约 {bad_minutes} 分钟）"
            f"的 AI 总结不完整，原因见对应条目；整体分析的结论未包含它们。"
        )
        lines.append("")

    trends = a.get("trends") or {}
    if trends.get("md"):
        lines.append("## 近期趋势")
        lines.append("")
        lines.append(trends["md"].strip())
        if trends.get("new_topics"):
            lines.append("")
            lines.append(f"- 新主题：{'、'.join(trends['new_topics'])}")
        if trends.get("fading_topics"):
            lines.append(f"- 减弱主题：{'、'.join(trends['fading_topics'])}")
        lines.append("")

    lines.append("## 单条视频总结")
    lines.append("")
    for idx, item in enumerate(bundle.items, 1):
        # 状态优先：失败 / 未完成的条目要一眼可见，不能被空字段吞掉
        state_note = ""
        if item["status"] == "failed":
            state_note = f"总结未完成：{item['error'] or '未知原因'}"
        elif item["status"] == "partial":
            state_note = f"总结不完整：{item['error'] or '模型输出异常'}"

        lines.append(f"### {idx}. {item['title']}")
        lines.append("")
        meta_bits = [item["up"], f"{item['watched_at']} 观看",
                     f"估算观看 {item['watch_minutes']} 分钟"]
        if item.get("completion"):
            meta_bits.append(f"估算进度 {item['completion']:.0%}")
        if item.get("quality_score") is not None:
            meta_bits.append(f"信息密度 {item['quality_score']}/10")
        meta_bits.append(f"依据：{EVIDENCE_LABEL.get(item['evidence'], item['evidence'])}")
        lines.append(" · ".join(b for b in meta_bits if b))
        lines.append("")
        theme_bits = [item.get("domain_label"), item.get("format_label"), item.get("intent_label")]
        theme_bits = [b for b in theme_bits if b]
        if theme_bits:
            lines.append("主题：" + " · ".join(theme_bits))
            lines.append("")
        if item["one_liner"]:
            lines.append(f"**{item['one_liner']}**")
            lines.append("")
        if state_note:
            lines.append(f"> ⚠️ {state_note}")
            lines.append("")
        if item["summary"]:
            lines.append(_demote_headings(item["summary"].strip(), level=4))
            lines.append("")
        if item.get("episodes"):
            titles = "、".join(item.get("series_titles") or [])[:160]
            lines.append(f"系列：共 {item['episodes']} 集 — {titles}")
            lines.append("")

        chapters = item.get("chapters") or []
        if chapters:
            lines.append("章节：")
            for ch in chapters:
                base = item["url"].split("?")[0]
                start = int(ch.get("start") or 0)
                lines.append(
                    f"- [{start // 60}:{start % 60:02d}]({base}?t={start}) "
                    f"{ch.get('title') or ''}"
                )
            lines.append("")

        if item["key_points"]:
            lines.append("要点：")
            lines.extend(f"- {p}" for p in item["key_points"])
            lines.append("")
        if item["action_items"]:
            lines.append("可以去做：")
            lines.extend(f"- [ ] {p}" for p in item["action_items"])
            lines.append("")
        if item["ads"]:
            ad_texts = [f"{ad.get('ts', '')} {ad.get('why', '')}".strip() for ad in item["ads"]]
            lines.append(f"⚠️ 含推广段落：{'；'.join(ad_texts)}")
            lines.append("")
        if item["tags"]:
            lines.append("标签：" + " ".join(f"`{t}`" for t in item["tags"]))
            lines.append("")
        if item.get("topics"):
            lines.append("细分主题：" + "、".join(item["topics"]))
            lines.append("")
        lines.append(f"[视频链接]({item['url']})")
        lines.append("")

    lines.append("---")
    lines.append("")
    lines.append(_stats_table_md(s))
    return "\n".join(lines).rstrip() + "\n"


def _demote_headings(text: str, *, level: int = 4) -> str:
    """把视频总结内部的标题降级，避免和日报自身的标题层级打架。"""
    out = []
    for line in text.splitlines():
        if line.startswith("#"):
            hashes = len(line) - len(line.lstrip("#"))
            out.append("#" * min(6, hashes + level - 1) + line[hashes:])
        else:
            out.append(line)
    return "\n".join(out)


def _stats_table_md(stats: dict[str, Any]) -> str:
    rows = [
        ("总观看时长（估算）", f"{stats.get('total_minutes', 0)} 分钟"),
        ("条数 / 去重", f"{stats.get('video_count', 0)} / {stats.get('distinct_videos', 0)}"),
        ("估算完播率", f"{(stats.get('completion_rate') or 0):.0%}"),
        ("单条中位观看（估算）", f"{stats.get('median_watch_minutes', 0)} 分钟"),
        ("最长观看时段（估算）", f"{stats.get('longest_session_minutes', 0)} 分钟"),
        ("内容依据分布", "，".join(
            f"{EVIDENCE_LABEL.get(k, k)} {v}" for k, v in (stats.get("evidence_mix") or {}).items()
        ) or "无"),
        ("识别出的推广", f"{stats.get('ads_flagged', 0)} 条"),
    ]
    out = ["## 数据附录", "", "| 指标 | 数值 |", "| --- | --- |"]
    out += [f"| {k} | {v} |" for k, v in rows]
    cats = stats.get("categories") or {}
    if cats:
        out += ["", "分区分布：" + "、".join(f"{k} {v}" for k, v in cats.items())]
    ups = stats.get("top_ups") or []
    if ups:
        out += ["", "估算观看时长最多的 UP 主：" + "、".join(f"{u['name']} {u['minutes']}分钟" for u in ups)]
    tags = stats.get("top_tags") or {}
    if tags:
        out += ["", "高频标签：" + "、".join(f"{k}({v})" for k, v in list(tags.items())[:12])]
    out += ["", f"> 口径说明：{WATCH_ESTIMATE_NOTE}"]
    return "\n".join(out)


# ------------------------------------------------------------------ HTML
def _inline_json(payload: Any) -> str:
    return json.dumps(payload, ensure_ascii=False).replace("</", "<\\/")


def render_html(bundle: ReportBundle) -> str:
    template = Path(__file__).with_name("templates") / "report.html"
    tpl = template.read_text(encoding="utf-8")
    data = bundle.as_dict()
    data["evidence_labels"] = EVIDENCE_LABEL
    data["watch_estimate_note"] = WATCH_ESTIMATE_NOTE
    return (
        tpl.replace("__TITLE__", html.escape(f"B站观看日报 · {bundle.date}"))
        .replace("__REPORT_JSON__", _inline_json(data))
    )


# ------------------------------------------------------------------ 封面
def _data_uri_for_cover(url: str, cache_dir: Path) -> str:
    local = _local_cover(url, cache_dir)
    if local is None:
        return ""
    try:
        raw = local.read_bytes()
    except OSError:
        return ""
    if len(raw) > 400_000:  # 太大就不内嵌，避免 HTML 膨胀
        return ""
    mime = mimetypes.guess_type(local.name)[0] or "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(raw).decode()}"


def _local_cover(url: str, cache_dir: Path) -> Path | None:
    ext = Path(url.split("?", 1)[0]).suffix or ".jpg"
    key = base64.urlsafe_b64encode(url.encode()).decode()[:80]
    candidate = cache_dir / f"{key}{ext}"
    return candidate if candidate.exists() else None


def save_report(bundle: ReportBundle, out_dir: Path, *, formats: Sequence[str],
                filename: str) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    stem = filename.format(date=bundle.date)
    if "markdown" in formats:
        path = out_dir / f"{stem}.md"
        path.write_text(render_markdown(bundle), encoding="utf-8")
        written["markdown"] = path
    if "html" in formats:
        path = out_dir / f"{stem}.html"
        path.write_text(render_html(bundle), encoding="utf-8")
        written["html"] = path
    return written


def copy_cover(source: Path, cache_dir: Path, url: str) -> None:
    """把抓到的封面按 URL 存入缓存目录，供 HTML 内嵌。"""
    cache_dir.mkdir(parents=True, exist_ok=True)
    ext = source.suffix or (Path(url.split("?", 1)[0]).suffix or ".jpg")
    key = base64.urlsafe_b64encode(url.encode()).decode()[:80]
    try:
        shutil.copyfile(source, cache_dir / f"{key}{ext}")
    except OSError:
        pass
