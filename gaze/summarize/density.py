"""视频信息密度评分（混合模式：70% 本地固定算法 + 30% 大模型语义分）。

纯 Python 标准库实现，零额外依赖、不耗 Token，可跨天稳定比较：
1. 信息熵（30%）：基于文本双字组丰富度与 zlib 压缩比，衡量去水程度；
2. 实体与数据密度（30%）：统计去重后的数字、百分比、版本、英文术语密度；
3. 结构与可落地性（25%）：结合关键要点、可执行项与章节结构完整度；
4. 纯净度（15%）：扣减高频口水词与已识别广告/推广段落。
"""

from __future__ import annotations

import math
import re
import zlib
from typing import Any, Mapping, Sequence

_NUM_OR_UNIT_RE = re.compile(r"\d+(?:\.\d+)?%?")
_TERM_RE = re.compile(r"\b[A-Za-z][A-Za-z0-9_.\-]{1,24}\b")
_FILLERS = (
    "然后", "就是", "那个", "其实吧", "哈哈", "兄弟们", "家人们",
    "老铁", "一键三连", "点赞投币", "关注一下", "废话不多说",
)
_EVIDENCE_COEF = {"strong": 1.0, "medium": 0.85, "weak": 0.55}


def _clamp(val: float, low: float = 0.0, high: float = 1.0) -> float:
    return max(low, min(high, val))


def _entropy_score(clean_text: str) -> float:
    n = len(clean_text)
    if n < 20:
        return 0.0
    bigrams = {clean_text[i: i + 2] for i in range(n - 1)}
    bigram_ratio = len(bigrams) / max(1, n - 1)
    # 典型口水文本约 0.15~0.35，高密度干货约 0.65~0.88
    bigram_norm = _clamp((bigram_ratio - 0.15) / 0.68)
    if n >= 400:
        raw = clean_text.encode("utf-8")
        cr = len(zlib.compress(raw, level=6)) / max(1, len(raw))
        # 长中文文本压缩比通常在 0.20（极水）到 0.52（极干）之间
        zlib_norm = _clamp((cr - 0.20) / 0.32)
        return round(10.0 * (0.5 * bigram_norm + 0.5 * zlib_norm), 1)
    return round(10.0 * bigram_norm, 1)


def _entity_score(source_text: str) -> float:
    n = len(source_text)
    if n < 10:
        return 0.0
    entities: set[str] = set()
    for m in _NUM_OR_UNIT_RE.findall(source_text):
        entities.add(m)
    for m in _TERM_RE.findall(source_text):
        entities.add(m.lower())
    per_k = len(entities) / max(0.25, n / 1000.0)
    return round(10.0 * _clamp(per_k / 26.0), 1)


def _structure_score(
    key_points: Sequence[str],
    action_items: Sequence[str],
    chapters: Sequence[Mapping[str, Any]],
) -> float:
    kp_cnt = sum(1 for k in key_points if str(k or "").strip())
    act_cnt = sum(1 for a in action_items if str(a or "").strip())
    chap_cnt = sum(1 for c in chapters if isinstance(c, Mapping) and str(c.get("title") or "").strip())
    kp_part = _clamp(kp_cnt / 5.0) * 0.45
    act_part = _clamp(act_cnt / 2.0) * 0.30
    chap_part = _clamp(chap_cnt / 4.0) * 0.25
    return round(10.0 * (kp_part + act_part + chap_part), 1)


def _clean_score(clean_text: str, ads: Sequence[Any]) -> float:
    n = len(clean_text)
    if n == 0:
        filler_ratio = 0.0
    else:
        filler_chars = sum(clean_text.count(w) * len(w) for w in _FILLERS)
        filler_ratio = filler_chars / n
    ads_penalty = min(0.4, 0.15 * len(list(ads or ())))
    clean_01 = max(0.0, 1.0 - _clamp(filler_ratio / 0.12) - ads_penalty)
    return round(10.0 * clean_01, 1)


def compute_density(
    *,
    text: str = "",
    duration_sec: int = 0,  # 预留字段，便于后续扩展时长归一化
    key_points: Sequence[str] = (),
    action_items: Sequence[str] = (),
    chapters: Sequence[Mapping[str, Any]] = (),
    ads: Sequence[Any] = (),
    evidence_quality: str = "weak",
    llm_score: float | None = None,
) -> dict[str, Any]:
    """计算视频信息密度（混合模式：70% 本地算法 + 30% 模型语义分）。"""
    _ = duration_sec
    clean_text = re.sub(r"\s+", "", text or "")
    fallback_text = re.sub(
        r"\s+", "", " ".join(str(k or "") for k in key_points)
    )
    basis_text = clean_text or fallback_text

    entropy = _entropy_score(basis_text)
    entity = _entity_score(clean_text or " ".join(str(k or "") for k in key_points))
    structure = _structure_score(key_points, action_items, chapters)
    clean = _clean_score(clean_text, ads)

    raw_local = 0.30 * entropy + 0.30 * entity + 0.25 * structure + 0.15 * clean
    eq = str(evidence_quality or "weak").strip().lower()
    coef = _EVIDENCE_COEF.get(eq, 0.7)
    local_score = round(_clamp(raw_local * coef, 0.0, 10.0), 1)
    if eq == "weak":
        local_score = min(5.0, local_score)

    llm_valid: float | None = None
    if llm_score is not None:
        try:
            v = float(llm_score)
            if math.isfinite(v):
                llm_valid = round(_clamp(v, 0.0, 10.0), 1)
        except (TypeError, ValueError):
            llm_valid = None

    if llm_valid is not None:
        score = round(0.7 * local_score + 0.3 * llm_valid, 1)
        if eq == "weak":
            score = min(5.0, score)
        mode = "hybrid"
    else:
        score = local_score
        mode = "local"

    return {
        "score": score,
        "local_score": local_score,
        "llm_score": llm_valid,
        "mode": mode,
        "evidence_coef": coef,
        "breakdown": {
            "entropy": entropy,
            "entity": entity,
            "structure": structure,
            "clean": clean,
        },
    }
