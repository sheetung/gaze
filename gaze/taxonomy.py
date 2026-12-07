"""受控主题体系（taxonomy）。

为什么要受控
------------
自由标签（"华为"、"RSS"、"好看"）无法跨天聚合，做不出画像。要画像就必须有
**稳定的维度**：同一个视频无论由谁打标，都应该落进同一套坐标里。

四个维度
--------
* ``domain``  看的是**什么领域**（科技数码 / 学习教育 / 娱乐搞笑 …）——用于画像主分布
* ``format``  是**什么形态**（教程 / 测评 / 资讯 / 叙事 / 娱乐 …）——区分「学」与「玩」
* ``intent``  你**为什么看**（学技能 / 做决策 / 放松 / 获取信息 / 找灵感）——画像的核心
* ``depth``   需要的**注意力深度**（浅 / 中 / 深）——配合观看时长看是否匹配

再加一个自由维度 ``topics``（细分主题词），用于标签云与跨视频关联。

规则分类器
----------
不依赖 LLM 也能给出**可解释的初判**（关键词加权）。LLM 可用时优先用 LLM
（见 ``llm_classify``），但规则永远作为兜底与校验：两者不一致时保留 LLM 结果
并把规则结果记为 ``rule_hint``，方便事后核对。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Mapping, Sequence

# --------------------------------------------------------------------- 词表
DOMAINS: list[tuple[str, str, str]] = [
    ("tech", "科技数码", "#5b8def"),
    ("dev", "编程开发", "#7b61ff"),
    ("science", "科学科普", "#0f9d76"),
    ("humanities", "人文历史", "#c084fc"),
    ("business", "财经商业", "#e8a33d"),
    ("education", "学习教育", "#2bb3c0"),
    ("life", "生活日常", "#f2895e"),
    ("food", "美食", "#e2645f"),
    ("entertainment", "娱乐搞笑", "#fb5c8d"),
    ("game", "游戏", "#8b93a7"),
    ("health", "健康健身", "#3ddc97"),
    ("media", "影视综艺", "#a78bfa"),
    ("other", "其他", "#9aa4b2"),
]

FORMATS: list[tuple[str, str]] = [
    ("course", "课程讲解"),
    ("tutorial", "教程教学"),
    ("review", "测评对比"),
    ("news", "资讯新闻"),
    ("opinion", "观点访谈"),
    ("story", "叙事vlog"),
    ("documentary", "纪录纪实"),
    ("showcase", "吃播展示"),
    ("entertainment", "娱乐整活"),
    ("other", "其他"),
]

INTENTS: list[tuple[str, str]] = [
    ("learn", "学技能"),
    ("decide", "做决策"),
    ("info", "获取信息"),
    ("inspire", "找灵感"),
    ("relax", "放松"),
]

DEPTHS: list[tuple[str, str]] = [
    ("skim", "浅"),
    ("medium", "中"),
    ("deep", "深"),
]

DOMAIN_LABEL = {k: zh for k, zh, _ in DOMAINS}
DOMAIN_COLOR = {k: c for k, _, c in DOMAINS}
FORMAT_LABEL = dict(FORMATS)
INTENT_LABEL = dict(INTENTS)
DEPTH_LABEL = dict(DEPTHS)

# 「学习型」用途：画像里用来算「学 vs 玩」
LEARNING_INTENTS = {"learn", "decide", "info"}
LEISURE_INTENTS = {"relax", "inspire"}

# --------------------------------------------------------------------- 可配置
# 以下四个维度的**默认值**只是起点。真实内容总会遇到装不进去的东西，所以：
#   1. 可以在 config.toml 的 [taxonomy] 里增删（见 config.example.toml）；
#   2. 内置值随时可以 disable；
#   3. 也可以只改标签文字，不动 key（key 是历史数据的主键，别轻易改）。

_BASE_DOMAINS: list[tuple[str, str, str]] = list(DOMAINS)
_BASE_FORMATS: list[tuple[str, str]] = list(FORMATS)
_BASE_INTENTS: list[tuple[str, str]] = list(INTENTS)
_BASE_DEPTHS: list[tuple[str, str]] = list(DEPTHS)

_EXTRA_COLORS = [
    "#5b8def", "#7b61ff", "#0f9d76", "#c084fc", "#e8a33d", "#2bb3c0",
    "#f2895e", "#e2645f", "#fb5c8d", "#8b93a7", "#3ddc97", "#a78bfa",
]


def _make_key(label: str, prefix: str, used: set[str]) -> str:
    """给自定义值生成一个稳定 key：纯 ASCII 直接转写，否则用序号兜底。"""
    ascii_slug = re.sub(r"[^0-9a-zA-Z]+", "_", label).strip("_").lower()
    key = ascii_slug or f"{prefix}_{len(used) + 1}"
    original = key
    n = 2
    while key in used:
        key = f"{original}_{n}"
        n += 1
    return key


def apply_overrides(cfg: Mapping[str, object] | None = None) -> None:
    """按 [taxonomy] 配置重建词表；不传参数等价于「恢复内置默认」。"""
    cfg = dict(cfg or {})
    disabled = {str(x).strip() for x in (cfg.get("disabled") or []) if str(x).strip()}

    def rebuild(base, extra_key: str, prefix: str, with_color: bool):
        rows: list[tuple] = []
        for row in base:
            if row[0] in disabled or row[1] in disabled:
                continue
            rows.append(tuple(row))
        used = {r[0] for r in rows}
        for raw in (cfg.get(extra_key) or []):
            text = str(raw).strip()
            if not text:
                continue
            if "|" in text:
                key, label = (part.strip() for part in text.split("|", 1))
            else:
                label = text
                key = _make_key(label, prefix, used)
            if not key or key in used or not label:
                continue
            used.add(key)
            if with_color:
                rows.append((key, label, _EXTRA_COLORS[len(rows) % len(_EXTRA_COLORS)]))
            else:
                rows.append((key, label))
        return rows

    domains = rebuild(_BASE_DOMAINS, "extra_domains", "domain", True)
    formats = rebuild(_BASE_FORMATS, "extra_formats", "format", False)
    intents = rebuild(_BASE_INTENTS, "extra_intents", "intent", False)
    depths = rebuild(_BASE_DEPTHS, "extra_depths", "depth", False)

    DOMAINS[:] = domains
    FORMATS[:] = formats
    INTENTS[:] = intents
    DEPTHS[:] = depths
    DOMAIN_LABEL.clear(); DOMAIN_LABEL.update({k: zh for k, zh, _ in domains})
    DOMAIN_COLOR.clear(); DOMAIN_COLOR.update({k: c for k, _, c in domains})
    FORMAT_LABEL.clear(); FORMAT_LABEL.update(dict(formats))
    INTENT_LABEL.clear(); INTENT_LABEL.update(dict(intents))
    DEPTH_LABEL.clear(); DEPTH_LABEL.update(dict(depths))

    # 新增的 intent 默认算「学习侧」，可以在配置里用 extra_leisure_intents 划到放松侧
    extra_leisure = {str(x).strip() for x in (cfg.get("extra_leisure_intents") or [])}
    LEISURE_INTENTS.clear()
    LEISURE_INTENTS.update({"relax", "inspire"} | extra_leisure)


# --------------------------------------------------------------------- 规则
# 关键词 -> 领域权重。命中即加分，长词权重更高。
_DOMAIN_KEYWORDS: dict[str, dict[str, int]] = {
    "tech": {
        "手机": 3, "华为": 3, "苹果": 2, "iphone": 3, "小米": 3, "ov": 1, "荣耀": 2,
        "鸿蒙": 3, "harmonyos": 3, "系统更新": 3, "watch": 2, "手表": 2, "耳机": 2,
        "平板": 2, "笔记本": 2, "充电": 2, "芯片": 3, "骁龙": 2, "相机": 2, "数码": 3,
        "开箱": 2, "测评": 2, "参数": 2, "续航": 2, "屏幕": 2,
    },
    "dev": {
        "代码": 3, "编程": 3, "python": 3, "javascript": 3, "java": 2, "rust": 3,
        "前端": 3, "后端": 3, "算法": 3, "数据库": 2, "rag": 3, "大模型": 2,
        "微服务": 3, "docker": 3, "git": 2, "重构": 2, "架构": 2, "接口": 2,
        "插件开发": 3, "部署": 2, "开源": 2,
    },
    "science": {
        "科普": 3, "生物": 3, "物理": 3, "化学": 2, "天文": 3, "宇宙": 3,
        "地理": 2, "进化": 2, "物种": 3, "实验": 2, "原理": 2, "辟谣": 2,
        "鉴定": 3, "红火蚁": 3, "昆虫": 3,
    },
    "humanities": {
        "历史": 3, "哲学": 3, "文学": 2, "文化": 2, "考古": 3, "文物": 2,
        "战争": 2, "朝代": 3, "人物": 1, "社会": 2, "人类学": 3,
    },
    "business": {
        "财经": 3, "经济": 3, "股票": 3, "基金": 3, "投资": 3, "利率": 3,
        "周期": 2, "商业": 3, "创业": 2, "行业": 2, "公司": 1, "供应链": 3,
    },
    "education": {
        "四级": 3, "六级": 3, "考研": 3, "雅思": 3, "托福": 3, "高考": 3,
        "英语": 3, "听力": 2, "阅读": 2, "作文": 2, "刷题": 2, "课程": 2,
        "教学": 2, "讲解": 2, "复习": 2, "背单词": 3,
    },
    "life": {
        "生活": 2, "日常": 2, "vlog": 2, "家务": 2, "收纳": 2, "装修": 2,
        "租房": 2, "宠物": 2, "家庭": 2, "情感": 2, "婚姻": 2, "生育": 2,
        "育儿": 2, "农村": 2, "三农": 3, "钓鱼": 2, "手工": 2,
        "鱼塘": 3, "老木头": 2, "木雕": 2, "恐育": 3, "生孩子": 2, "该不该生": 3,
        "井盖": 3, "房间": 1, "代际": 2,
    },
    "food": {
        "美食": 3, "做菜": 3, "菜谱": 3, "吃播": 3, "探店": 3, "宵夜": 3,
        "锅包肉": 3, "烘焙": 3, "厨艺": 3, "料理": 3, "试吃": 3,
    },
    "entertainment": {
        "搞笑": 3, "沙雕": 3, "段子": 3, "整活": 3, "吐槽": 3, "鬼畜": 3,
        "综艺": 2, "综艺梗": 3, "黄磊": 2, "明星": 2, "爆笑": 3,
    },
    "game": {
        "游戏": 3, "原神": 3, "王者": 3, "lol": 3, "steam": 3, "主机": 2,
        "攻略": 2, "开荒": 2, "模组": 2, "丝袜模拟器": 3, "bettergi": 3,
    },
    "health": {
        "健身": 3, "减脂": 3, "增肌": 3, "跑步": 2, "睡眠": 2, "颈椎": 2,
        "体检": 2, "健康": 2, "营养": 2, "拉伸": 2,
    },
    "media": {
        "电影": 3, "电视剧": 3, "影评": 3, "纪录片": 3, "番剧": 3, "动漫": 3,
        "解说": 2, "剪辑": 2, "音乐": 2, "mv": 2,
    },
}

_FORMAT_KEYWORDS: dict[str, dict[str, int]] = {
    "course": {"课程": 3, "第一讲": 3, "第二讲": 3, "系统课": 3, "网课": 3,
               "全程": 1, "基础班": 3, "冲刺": 2},
    "tutorial": {"教程": 3, "怎么": 2, "如何": 2, "手把手": 3, "教学": 3,
                 "上手": 2, "从零": 3, "实战": 2, "入门": 2, "做法": 2},
    "review": {"测评": 3, "对比": 3, "体验": 2, "值不值": 3, "选": 2, "横评": 3,
               "实测": 3, "上手体验": 3, "配置": 2, "怎么选": 3},
    "news": {"更新": 3, "发布": 3, "来了": 2, "消息": 2, "资讯": 3, "官宣": 3,
             "版本": 2, "推送": 2},
    "opinion": {"访谈": 3, "对话": 3, "坦白局": 3, "观点": 3, "怎么看": 2,
                "聊": 2, "解读": 2},
    "story": {"vlog": 3, "日常": 2, "记录": 2, "一天": 2, "跟我": 2},
    "documentary": {"纪实": 3, "纪录": 3, "调查": 3, "背后": 2, "揭秘": 2,
                    "鉴定": 3, "除虫": 2, "灭杀": 2, "治理": 2, "冷知识": 2,
                    "小知识": 2, "原理": 2},
    "showcase": {"吃播": 3, "宵夜": 2, "试吃": 2, "开箱": 2, "逛": 2},
    "entertainment": {"搞笑": 3, "整活": 3, "吐槽": 3, "沙雕": 3, "段子": 3,
                      "离谱": 2, "笑": 2},
}

_DEPTH_HINTS = {
    "deep": {"原理": 2, "深入": 3, "详解": 3, "源码": 3, "底层": 3, "完整": 2,
             "系统课": 3, "长": 1, "讲透": 3},
    "skim": {"一分钟": 3, "秒懂": 3, "速览": 3, "小知识": 3, "冷知识": 3, "盘点": 2},
}


def _norm(text: str) -> str:
    return (text or "").lower()


def _score(text: str, table: Mapping[str, Mapping[str, int]]) -> dict[str, float]:
    scores: dict[str, float] = {}
    for key, words in table.items():
        total = 0.0
        for word, weight in words.items():
            w = word.lower()
            if w and w in text:
                # 长词更可信；短词做降权，避免「我」「讲」这类噪声主导
                total += weight * (1.0 + min(len(w), 6) / 12.0)
        if total > 0:
            scores[key] = round(total, 2)
    return scores


def _pick(scores: Mapping[str, float], default: str) -> tuple[str, float]:
    if not scores:
        return default, 0.0
    key = max(scores, key=lambda k: scores[k])
    total = sum(scores.values()) or 1.0
    return key, round(scores[key] / total, 3)


@dataclass
class TagResult:
    domain: str
    domain_confidence: float
    format: str
    format_confidence: float
    intent: str
    depth: str
    topics: list[str] = field(default_factory=list)
    source: str = "rule"
    rule_hint: dict[str, str] = field(default_factory=dict)

    def as_dict(self) -> dict[str, object]:
        return {
            "domain": self.domain,
            "domain_confidence": self.domain_confidence,
            "format": self.format,
            "format_confidence": self.format_confidence,
            "intent": self.intent,
            "depth": self.depth,
            "topics": self.topics,
            "source": self.source,
            "rule_hint": self.rule_hint,
        }


_FORMAT_TO_INTENT = {
    "course": "learn",
    "tutorial": "learn",
    "review": "decide",
    "news": "info",
    "opinion": "info",
    "documentary": "info",
    "story": "relax",
    "showcase": "relax",
    "entertainment": "relax",
    "other": "info",
}

_FORMAT_TO_DEPTH = {
    "course": "deep",
    "tutorial": "medium",
    "review": "medium",
    "news": "skim",
    "opinion": "medium",
    "documentary": "medium",
    "story": "skim",
    "showcase": "skim",
    "entertainment": "skim",
    "other": "medium",
}


def classify_by_rules(
    *,
    title: str,
    tags: Sequence[str] = (),
    desc: str = "",
    category: str = "",
    duration: int = 0,
) -> TagResult:
    """纯规则分类：不联网、可解释、结果稳定。"""
    text = _norm(" ".join([title or "", " ".join(tags or []), desc or "", category or ""]))

    domain_scores = _score(text, _DOMAIN_KEYWORDS)
    domain, dconf = _pick(domain_scores, "other")

    format_scores = _score(text, _FORMAT_KEYWORDS)
    fmt, fconf = _pick(format_scores, "other")

    # 深度：显式提示优先，其次按时长推断
    depth = _FORMAT_TO_DEPTH.get(fmt, "medium")
    deep_hits = sum(1 for w in _DEPTH_HINTS["deep"] if w in text)
    skim_hits = sum(1 for w in _DEPTH_HINTS["skim"] if w in text)
    if deep_hits > skim_hits:
        depth = "deep"
    elif skim_hits > deep_hits:
        depth = "skim"
    elif duration:
        if duration >= 1200:
            depth = "deep"
        elif duration <= 300:
            depth = "skim"

    # 意图：由形态推导，再按标题里的诉求词修正
    intent = _FORMAT_TO_INTENT.get(fmt, "info")
    if any(w in text for w in ("怎么选", "值不值", "对比", "选购", "该不该", "要不要")):
        intent = "decide"
    elif any(w in text for w in ("教程", "怎么", "如何", "教学", "从零", "入门", "做法")):
        intent = "learn"
    elif domain in ("entertainment", "game") or any(w in text for w in ("搞笑", "整活", "吃播")):
        intent = "relax"

    # 细分主题：从原始 tags 里挑具体的、再去重
    topics = _clean_topics(tags)

    return TagResult(
        domain=domain, domain_confidence=dconf,
        format=fmt, format_confidence=fconf,
        intent=intent, depth=depth, topics=topics, source="rule",
    )


_STOP_TOPICS = {
    "视频", "日常", "记录", "生活", "原创", "自制", "搞笑", "热门", "推荐", "合集",
    "教程", "分享", "vlog", "杂谈", "整活", "高能", "名场面",
}


def _clean_topics(tags: Iterable[str], limit: int = 6) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for raw in tags or []:
        text = re.sub(r"\s+", "", str(raw or ""))
        if not text or len(text) > 12:
            continue
        if text.lower() in _STOP_TOPICS or text in _STOP_TOPICS:
            continue
        if text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= limit:
            break
    return out


# --------------------------------------------------------------------- LLM
CLASSIFY_SYSTEM = (
    "你是内容分类器。只依据给定的标题、标签、简介、分区、时长判断，不要臆测内容。"
    "任务是把视频归入四个维度，并为它起 3-5 个具体的细分主题词。"
)

CLASSIFY_PROMPT = """给下面这个 B站视频打标。

标题：{title}
UP主：{up}
分区：{category}
标签：{tags}
简介：{desc}
时长：{duration} 秒
字幕节选（可能为空）：{excerpt}

# 已有词表（按使用频率排序，请优先复用）
领域：{domains}
内容形态：{formats}
观看用途：{intents}
注意力深度：{depths}

# 规则
1. **能复用就复用**：上面的词里如果有一个能准确描述，就直接用那个词，不要另造近义词。
2. 只有确实都不合适时，才新建一个词——用简短的中文短语（2-8 字），不要带编号或解释。
3. 四个维度各选一个；细分主题给 3-5 个更具体的词（可以复用也可以新建）。

只输出 JSON（值都用中文词本身，不要用 id）：
{{
  "domain": "领域词",
  "format": "形态词",
  "intent": "用途词",
  "depth": "深度词",
  "topics": ["细分主题1", "细分主题2"],
  "confidence": 0.0 到 1.0
}}
"""


def build_classify_messages(
    *,
    title: str,
    up: str = "",
    category: str = "",
    tags: Sequence[str] = (),
    desc: str = "",
    duration: int = 0,
    excerpt: str = "",
    vocab: Mapping[str, Sequence[str]] | None = None,
) -> list[dict[str, str]]:
    """构造打标提示词。``vocab`` 是各维度的现有词，用于「复用优先」。"""
    vocab = vocab or {}
    return [
        {"role": "system", "content": CLASSIFY_SYSTEM},
        {"role": "user", "content": CLASSIFY_PROMPT.format(
            title=title, up=up, category=category or "未知",
            tags="、".join(tags or []) or "无",
            desc=(desc or "")[:300] or "无",
            duration=duration or 0,
            excerpt=(excerpt or "")[:600] or "（无字幕）",
            domains="、".join(vocab.get("domain") or []) or "（词表为空，请自行起词）",
            formats="、".join(vocab.get("format") or []) or "（同上）",
            intents="、".join(vocab.get("intent") or []) or "（同上）",
            depths="、".join(vocab.get("depth") or []) or "（同上）",
        )},
    ]


def normalize_llm_result(data: Mapping[str, object], fallback: TagResult) -> TagResult:
    """把模型输出规整到词表内；非法值退回规则结果，避免脏数据污染画像。"""
    def pick(key: str, valid: set[str], default: str) -> str:
        value = str(data.get(key) or "").strip()
        return value if value in valid else default

    domain = pick("domain", {k for k, _, _ in DOMAINS}, fallback.domain)
    fmt = pick("format", {k for k, _ in FORMATS}, fallback.format)
    intent = pick("intent", {k for k, _ in INTENTS}, fallback.intent)
    depth = pick("depth", {k for k, _ in DEPTHS}, fallback.depth)

    topics = data.get("topics")
    if not isinstance(topics, list):
        topics = fallback.topics
    cleaned = _clean_topics([str(t) for t in topics][:8])

    try:
        conf = float(data.get("confidence") or 0.0)
    except (TypeError, ValueError):
        conf = 0.0
    conf = min(1.0, max(0.0, conf))

    return TagResult(
        domain=domain, domain_confidence=conf,
        format=fmt, format_confidence=conf,
        intent=intent, depth=depth, topics=cleaned or fallback.topics,
        source="llm",
        rule_hint={"domain": fallback.domain, "format": fallback.format,
                   "intent": fallback.intent, "depth": fallback.depth},
    )
