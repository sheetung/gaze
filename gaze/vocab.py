"""词表运行时：AI 自动生长 + 复用优先。

设计
----
* ``tag_vocab`` 表是唯一事实来源，按维度（domain/format/intent/depth/topic）存 key→label；
* 每次打标前读出该维度的现有词，喂给模型当候选，模型「能复用就复用」；
* 模型返回中文标签，这里负责**解析成稳定的 key**：命中已有就沿用，否则新建并登记；
* 代码里那份初始列表只是「种子」，用于冷启动，可以随时禁用。
"""

from __future__ import annotations

import re
from typing import Iterable

from .store import Store
from .taxonomy import (
    DEPTH_LABEL,
    DOMAIN_COLOR,
    DOMAIN_LABEL,
    FORMAT_LABEL,
    INTENT_LABEL,
    _BASE_DEPTHS,
    _BASE_DOMAINS,
    _BASE_FORMATS,
    _BASE_INTENTS,
)

DIMENSION_LABELS: dict[str, str] = {
    "domain": "领域",
    "format": "内容形态",
    "intent": "观看用途",
    "depth": "注意力深度",
    "topic": "细分主题",
}

_EXTRA_COLORS = [
    "#5b8def", "#7b61ff", "#0f9d76", "#c084fc", "#e8a33d", "#2bb3c0",
    "#f2895e", "#e2645f", "#fb5c8d", "#8b93a7", "#3ddc97", "#a78bfa",
]


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def _make_key(label: str, used: set[str]) -> str:
    ascii_slug = re.sub(r"[^0-9a-zA-Z]+", "_", label).strip("_").lower()
    key = ascii_slug or f"v{len(used) + 1}"
    if key in used:
        n = 2
        base = key
        while key in used:
            key = f"{base}_{n}"
            n += 1
    return key


# ------------------------------------------------------------------ 种子
def ensure_seeds(store: Store) -> None:
    """把代码里的初始词表写入库（只在该维度为空时执行一次）。"""
    seeded = {r["dimension"] for r in store.vocab_rows()}
    for dimension, rows in (
        ("domain", _BASE_DOMAINS),
        ("format", _BASE_FORMATS),
        ("intent", _BASE_INTENTS),
        ("depth", _BASE_DEPTHS),
    ):
        if dimension in seeded:
            continue
        for row in rows:
            store.add_vocab_term(dimension, row[0], row[1], source="seed")
    recount_usage(store)


def recount_usage(store: Store) -> None:
    """用 video_tags 的实际用量回填词频，让「常用词排前面」有意义。"""
    for dimension, column in (("domain", "domain"), ("format", "format"),
                              ("intent", "intent"), ("depth", "depth")):
        try:
            store._conn.execute(
                "UPDATE tag_vocab SET usage = COALESCE((SELECT COUNT(*) FROM video_tags "
                "WHERE " + column + " = tag_vocab.key), 0) WHERE dimension = ?",
                (dimension,),
            )
        except Exception:
            continue
    store._conn.commit()


# ------------------------------------------------------------------ 同步到内存
def sync_labels(store: Store) -> None:
    """把库里累积的词表同步进内存，供渲染/画像/词表展示直接用。

    同时更新 *LABEL 字典与 DOMAINS 等列表（原地修改，保证各模块的
    `from .taxonomy import DOMAIN_LABEL` 引用同步生效）。
    """
    from .taxonomy import DOMAINS, FORMATS, INTENTS, DEPTHS

    mapping = (
        ("domain", DOMAIN_LABEL, DOMAIN_COLOR, DOMAINS, True),
        ("format", FORMAT_LABEL, None, FORMATS, False),
        ("intent", INTENT_LABEL, None, INTENTS, False),
        ("depth", DEPTH_LABEL, None, DEPTHS, False),
    )
    for dimension, label_dict, color_dict, rows_list, with_color in mapping:
        rows = store.vocab_rows(dimension)
        if not rows:
            continue
        label_dict.clear()
        label_dict.update({r["key"]: r["label"] for r in rows})
        if with_color and color_dict is not None:
            color_dict.clear()
            rows_list[:] = []
            for idx, r in enumerate(rows):
                color = _EXTRA_COLORS[idx % len(_EXTRA_COLORS)]
                color_dict[r["key"]] = color
                rows_list.append((r["key"], r["label"], color))
        else:
            rows_list[:] = [(r["key"], r["label"]) for r in rows]


# ------------------------------------------------------------------ 读取候选
def candidates(store: Store, dimension: str, limit: int = 24) -> list[str]:
    """给模型看的候选词：按使用频率排序，取前 N 个。"""
    rows = store.vocab_rows(dimension)[:limit]
    return [r["label"] for r in rows]


def all_candidates(store: Store, limit: int = 24) -> dict[str, list[str]]:
    return {
        d: candidates(store, d, limit)
        for d in ("domain", "format", "intent", "depth")
    }


# ------------------------------------------------------------------ 解析
def resolve(store: Store, dimension: str, label: str, *, source: str = "ai") -> str | None:
    """把模型给的中文标签解析成稳定 key：命中已有就复用，否则新建。"""
    label = str(label or "").strip()
    if not label:
        return None
    rows = store.vocab_rows(dimension)
    target = _norm(label)
    for row in rows:
        if row["key"] == label:            # 模型直接给了 key
            store.touch_vocab(dimension, row["key"])
            return row["key"]
        if _norm(row["label"]) == target:
            store.touch_vocab(dimension, row["key"])
            return row["key"]

    used = {r["key"] for r in rows}
    key = _make_key(label, used)
    store.add_vocab_term(dimension, key, label, source=source)
    store.touch_vocab(dimension, key)
    return key


def register_topics(store: Store, topics: Iterable[str]) -> list[str]:
    """细分主题同样进词表：既能被后续视频复用，也能在画像里按词聚合。"""
    out: list[str] = []
    for topic in topics or []:
        text = str(topic).strip()
        if not text:
            continue
        resolve(store, "topic", text, source="ai")
        out.append(text)
    return out
