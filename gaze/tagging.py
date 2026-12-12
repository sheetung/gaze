"""打标：开放词表 + 复用优先。

流程
----
1. 规则分类给一个初判（离线可用，作为兜底）；
2. 有模型时，把**库里已累积的词表**作为候选喂给模型，要求「能复用就复用」；
3. 模型返回的中文标签再由 :mod:`gaze.vocab` 解析成稳定 key（命中即复用，否则新建登记）；
4. 新建的词从此进入候选池，后续视频会优先复用——词表越用越稳。

没有 store（例如单元测试）时退化为纯规则结果。
"""

from __future__ import annotations

from typing import Any, Sequence

from . import vocab as vocab_mod
from .llm.client import LLMClient
from .store import Store
from .taxonomy import TagResult, build_classify_messages, classify_by_rules

_DIMENSIONS = ("domain", "format", "intent", "depth")


def resolve_taxonomy_data(
    data: Any,
    *,
    store: Store,
    title: str,
    up: str = "",
    category: str = "",
    tags: Sequence[str] = (),
    desc: str = "",
    duration: int = 0,
    rules: TagResult | None = None,
) -> TagResult | None:
    """将模型内联返回的 taxonomy 字典解析并写入词表；无效或四维全空则返回 None。"""
    if not isinstance(data, dict) or not data:
        return None
    if not any(str(data.get(dim) or "").strip() for dim in _DIMENSIONS):
        return None

    if rules is None:
        rules = classify_by_rules(
            title=title, tags=tags, desc=desc, category=category, duration=duration
        )

    vocab_mod.ensure_seeds(store)
    resolved: dict[str, str] = {}
    for dim in _DIMENSIONS:
        raw = data.get(dim)
        key = vocab_mod.resolve(store, dim, raw) if raw else None
        resolved[dim] = key or getattr(rules, dim)

    topics = data.get("topics")
    if isinstance(topics, list) and topics:
        topics_clean = [str(t).strip() for t in topics if str(t).strip()][:6]
        vocab_mod.register_topics(store, topics_clean)
    else:
        topics_clean = list(rules.topics)

    vocab_mod.sync_labels(store)

    try:
        confidence = float(data.get("confidence") or 0.0)
    except (TypeError, ValueError):
        confidence = 0.0

    return TagResult(
        domain=resolved["domain"], domain_confidence=min(1.0, max(0.0, confidence)),
        format=resolved["format"], format_confidence=min(1.0, max(0.0, confidence)),
        intent=resolved["intent"], depth=resolved["depth"],
        topics=topics_clean or list(rules.topics),
        source="llm",
        rule_hint={"domain": rules.domain, "format": rules.format,
                   "intent": rules.intent, "depth": rules.depth},
    )


async def tag_video(
    llm: LLMClient | None,
    *,
    title: str,
    up: str = "",
    category: str = "",
    tags: Sequence[str] = (),
    desc: str = "",
    duration: int = 0,
    excerpt: str = "",
    store: Store | None = None,
) -> TagResult:
    rules = classify_by_rules(
        title=title, tags=tags, desc=desc, category=category, duration=duration
    )

    has_llm = llm is not None and bool(getattr(llm.settings, "api_key", ""))
    if store is None or not has_llm:
        if store is not None:
            # 规则结果也计入词表使用次数，保持词频统计有意义
            vocab_mod.ensure_seeds(store)
            for dim in _DIMENSIONS:
                vocab_mod.resolve(store, dim, getattr(rules, dim), source="rule")
        return rules

    vocab_mod.ensure_seeds(store)
    candidates = vocab_mod.all_candidates(store)

    try:
        data, _ = await llm.chat_json(
            build_classify_messages(
                title=title, up=up, category=category, tags=tags,
                desc=desc, duration=duration, excerpt=excerpt, vocab=candidates,
            ),
            model=llm.settings.item_model,
            temperature=0.0,
            max_tokens=500,
        )
    except Exception:
        return rules

    resolved = resolve_taxonomy_data(
        data, store=store, title=title, up=up, category=category,
        tags=tags, desc=desc, duration=duration, rules=rules,
    )
    return resolved if resolved is not None else rules


def tag_payload(result: TagResult) -> dict[str, Any]:
    return result.as_dict()
