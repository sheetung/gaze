"""平台无关的字幕质量规则，仅依赖标准库。"""

from __future__ import annotations

import re
from typing import Any, Iterable


# 字幕与标题相关性的最低命中率。低于此值视为“错轨”。
RELEVANCE_MIN = 0.12
# 标题有效词少于这个数量时不做相关性判断（纯 emoji / 系列名标题无法判断）
_MIN_NEEDLES = 2


def min_chars(duration=0):
    """短片按每秒一字放宽，下限 20，未知时长沿用 80。"""
    return max(20, min(80, int(duration))) if duration and duration > 0 else 80


def language_code(value):
    """未报告语种时留空，不把未知语种标成中文。"""
    return value.lower() if isinstance(value, str) and re.fullmatch(r'[a-zA-Z]{2,3}(?:-[a-zA-Z]{2,4})?', value) else ''


def timeline_mismatch(segments, duration):
    """对照分集完整时长而非观看时长检查时间轴，正常或时长未知时返回空串。"""
    if not duration or duration <= 0:
        return ''
    limit = duration + max(5, min(30, duration * 0.02))
    for seg in segments or ():
        if not isinstance(seg, dict):
            return '字幕时间轴异常'
        for key in ('start', 'end'):
            try:
                stamp = float(seg.get(key) or 0)
            except (TypeError, ValueError, OverflowError):
                return '字幕时间轴异常'
            if not 0 <= stamp <= limit:
                return '字幕时间轴超出视频时长'
    return ''


def coverage_ratio(segments: list[dict[str, Any]]) -> float:
    """时间轴覆盖率：已覆盖时长 / (最后一句结束时间)。

    按开始时间排序的字幕片段重叠时只计一次。分母不是视频总时长。
    """
    if not segments:
        return 0.0
    covered = 0.0
    end_cursor = 0.0
    for seg in segments:
        start = max(seg["start"], end_cursor)
        if seg["end"] > start:
            covered += seg["end"] - start
        end_cursor = max(end_cursor, seg["end"])
    if end_cursor <= 0:
        return 0.0
    return round(min(1.0, covered / end_cursor), 4)


def title_needles(title: str, tags: Iterable[str] = ()) -> list[str]:
    """从标题与标签里抽出可用来比对的关键词。

    中文标题没有空格，除了整词还会切出 2 字片段，提高与口语字幕的命中概率；
    中文与拉丁字母相邻处会被切开（``华为WATCH`` → ``华为`` / ``watch``）。
    """
    raw = f"{title} " + " ".join(str(t) for t in tags or [])
    # 先在中英边界插入空格，再按非字母数字切分
    raw = re.sub(
        r"(?<=[\u4e00-\u9fff])(?=[A-Za-z0-9])|(?<=[A-Za-z0-9])(?=[\u4e00-\u9fff])",
        " ",
        raw,
    )
    cleaned = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", " ", raw)
    words: list[str] = []
    for word in cleaned.split():
        if len(word) < 2 or word.isdigit():
            continue
        # “噔噔噔噔”这类单字重复不是有效关键词
        if len(set(word)) == 1:
            continue
        words.append(word.lower())
        if re.fullmatch(r"[\u4e00-\u9fff]{4,}", word):
            words.extend(word[i:i + 2] for i in range(0, len(word) - 1, 2))
    # 去重保序
    seen: set[str] = set()
    out: list[str] = []
    for word in words:
        if word not in seen:
            seen.add(word)
            out.append(word)
    return out


def relevance_score(title: str, tags: Iterable[str], text: str) -> float | None:
    """标题/标签关键词在字幕正文中的命中率。

    返回 ``None`` 表示“无法判断”（标题没有可用实词），此时不应据此丢弃字幕。
    """
    needles = title_needles(title, tags)
    if len(needles) < _MIN_NEEDLES:
        return None
    body = (text or "")[:2000].lower()
    if not body:
        return 0.0
    hits = sum(1 for needle in needles[:40] if needle in body)
    return round(hits / min(len(needles), 40), 3)


def text_similarity(left: str, right: str) -> float:
    """字符级 Jaccard 相似度，用于判断两次下载的内容是否一致。"""
    if not left or not right:
        return 0.0
    a = set(left[:4000])
    b = set(right[:4000])
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)
