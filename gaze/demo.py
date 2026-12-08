"""离线演示数据（``gaze demo`` 使用）。

**这里的全部内容都是虚构的**：标题、UP 主、时长、摘要、标签、画像都为演示
而编造，不对应任何真实视频或个人。真实运行时所有内容都来自你自己的账号数据，
且只会写进本地 ``data/``（已在 .gitignore 中排除）。

用途：让第一次打开项目的人在不联网、不配 Key 的情况下，就能看到完整效果。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

DEMO_DATE_OFFSET = 1  # 昨天

# 演示数据的 bvid 统一前缀：既便于识别，也用于「不许污染真实库」的护栏
DEMO_BVID_PREFIX = "BV1" + "demo"


def _ts(tz: ZoneInfo, day: int, hour: int, minute: int) -> int:
    base = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    base = base - timedelta(days=day)
    return int(base.replace(hour=hour, minute=minute).timestamp())


DEMO_CHAPTERS = {
    "BV1demo00001": [
        {"start": 60, "label": "1:00", "title": "为什么要自己搭 RAG"},
        {"start": 420, "label": "7:00", "title": "分块策略与召回率的关系"},
        {"start": 960, "label": "16:00", "title": "重排模型怎么选"},
        {"start": 1500, "label": "25:00", "title": "评测指标与调参结论"},
    ],
    "BV1demo00002": [
        {"start": 45, "label": "0:45", "title": "先看优化前的性能面板"},
        {"start": 380, "label": "6:20", "title": "拆包与关键 CSS"},
        {"start": 900, "label": "15:00", "title": "图片格式切换的实际收益"},
    ],
    "BV1demo00003": [
        {"start": 90, "label": "1:30", "title": "利率如何驱动信贷"},
        {"start": 700, "label": "11:40", "title": "信用收缩为什么最危险"},
    ],
}


def build_demo_fixtures(tz_name: str = "Asia/Shanghai") -> dict:
    tz = ZoneInfo(tz_name)
    day = DEMO_DATE_OFFSET
    date = (datetime.now(tz) - timedelta(days=day)).strftime("%Y-%m-%d")

    videos = [
        {
            "bvid": "BV1demo00001",
            "title": "【示例】从零实现一个 RAG 检索系统：分块、召回与重排",
            "up_name": "示例技术UP", "duration": 1860, "watch": 1620,
            "hour": 9, "minute": 12, "category": "技术", "evidence": "strong",
            "domain": "dev", "format": "tutorial", "intent": "learn", "depth": "medium",
            "topics": ["RAG", "向量检索", "评测集"],
            "one_liner": "把 RAG 拆成切块、向量召回、重排三步，并用一套可量化的评测指标选参数。",
            "key_points": [
                "切块 500-800 字、重叠 10%-15% 在中文语料上召回最稳",
                "召回只是候选，重排（交叉编码器）才是精度提升的大头",
                "评测要看命中率与答案忠实度两个维度，不能只看相似度",
            ],
            "tags": ["RAG", "向量检索", "大模型应用"],
            "score": 8.6,
            "summary": (
                "## 三步拆解\n\n"
                "1. **切块**：按语义边界切，避免把一句话劈开；重叠 10%-15% 能显著减少"
                "「答案被切断」的召回失败。\n"
                "2. **召回**：向量库先捞 20-50 条候选，别指望 top1 就是对的。\n"
                "3. **重排**：用交叉编码器对候选打分，这一步对最终答案质量影响最大。\n\n"
                "## 评测\n\n作者强调先做离线评测集（问题 → 正确片段）再调参，"
                "否则改动全靠感觉。"
            ),
            "action_items": ["用现有语料搭一个 50 条问题的评测集", "对比加不加重排的命中率差异"],
            "ads": [],
        },
        {
            "bvid": "BV1demo00002",
            "title": "【示例】前端性能优化实战：首屏从 3.2s 到 0.9s",
            "up_name": "示例前端UP", "duration": 1420, "watch": 1200,
            "hour": 10, "minute": 5, "category": "技术", "evidence": "strong",
            "domain": "dev", "format": "tutorial", "intent": "learn", "depth": "medium",
            "topics": ["前端性能", "Web 优化", "工程化"],
            "one_liner": "用资源拆包、关键 CSS 内联、图片格式切换三招把首屏压掉 70%。",
            "key_points": [
                "先做基线测量（LCP/INP/CLS），再动手优化",
                "首屏关键 CSS 内联，其余样式异步加载",
                "图片统一转 WebP/AVIF，配 srcset 按需加载",
            ],
            "tags": ["前端性能", "Web 优化", "工程化"],
            "score": 7.8,
            "summary": (
                "作者按「先测量、再优化、最后回归」的顺序讲，避免了凭感觉优化。\n\n"
                "三个最有效的手段：拆包减少首屏 JS、关键 CSS 内联消除渲染阻塞、"
                "图片现代格式 + 懒加载。还演示了如何用 Lighthouse 与真实用户指标交叉验证。"
            ),
            "action_items": ["给自己的项目跑一次 Lighthouse 基线"],
            "ads": [],
        },
        {
            "bvid": "BV1demo00003",
            "title": "【示例】三十分钟讲清楚宏观经济的周期与利率",
            "up_name": "示例财经UP", "duration": 1900, "watch": 700,
            "hour": 20, "minute": 5, "category": "财经", "evidence": "medium",
            "domain": "business", "format": "opinion", "intent": "info", "depth": "medium",
            "topics": ["宏观经济", "利率", "经济周期"],
            "one_liner": "用利率与信贷的相互作用解释经济周期，强调「信用收缩」是最危险的阶段。",
            "key_points": [
                "利率不是独立变量，它通过信贷影响资产价格与实体需求",
                "信用收缩的特征是「借新还旧」链条断裂",
                "判断周期位置要看信贷增速而非单一价格指标",
            ],
            "tags": ["宏观经济", "利率", "经济周期"],
            "score": 7.2,
            "summary": (
                "视频用一条主线串起：利率 → 信贷 → 资产价格 → 实体需求。\n\n"
                "作者认为周期中最需要警惕的是信用收缩期，因为此时抵押品价值下降与"
                "再融资压力叠加。**只看了约 12 分钟**（总长 31 分钟），后半段关于"
                "具体指标的部分没有看完，结论可能不完整。"
            ),
            "action_items": [],
            "ads": [{"ts": "18:20", "why": "画面出现理财课程二维码与优惠信息"}],
        },
        {
            "bvid": "BV1demo00004",
            "title": "【示例】十分钟上手一个开源笔记工具的插件开发",
            "up_name": "示例工具UP", "duration": 600, "watch": 560,
            "hour": 21, "minute": 30, "category": "技术", "evidence": "weak",
            "domain": "dev", "format": "tutorial", "intent": "learn", "depth": "skim",
            "topics": ["插件开发", "工具链"],
            "one_liner": "十分钟入门：从模板生成插件骨架，到热重载调试。",
            "key_points": ["插件目录 = manifest + 入口文件 + 样式", "调试靠热重载，改完立即生效"],
            "tags": ["插件开发", "工具链"],
            "score": 6.4,
            "summary": (
                "视频未获取到字幕，以下依据标题、简介与画面采样：\n\n"
                "- 画面在 IDE 与工具界面之间切换，演示新建插件目录、安装依赖、启动调试；\n"
                "- 中途有一张依赖安装报错的截图，作者现场解决。\n\n"
                "**内容依据较弱，建议直接看原视频或仓库文档。**"
            ),
            "action_items": [],
            "ads": [],
        },
        {
            "bvid": "BV1demo00005",
            "title": "【示例】四款旗舰智能手表横评：轻薄和续航怎么选",
            "up_name": "示例数码UP", "duration": 960, "watch": 830,
            "hour": 13, "minute": 40, "category": "科技", "evidence": "strong",
            "domain": "tech", "format": "review", "intent": "decide", "depth": "medium",
            "topics": ["智能手表", "续航取舍", "材质工艺"],
            "one_liner": "轻薄款把厚度压到 6.8mm、重量 27g，代价是续航约为长续航款的 1/2.5。",
            "key_points": [
                "极致轻薄靠折叠主板 + 异形电池实现",
                "屏幕规格与次旗舰同款，但封装更先进、屏占比更高",
                "健康功能上独享「一键微体检」，30 秒测 16 项",
            ],
            "tags": ["智能手表", "数码测评", "续航"],
            "score": 8.4,
            "summary": (
                "## 取舍很清楚\n\n长续航款把技能点全加在电池上，轻薄款走完全相反的路："
                "**薄、轻、精致，续航「够用就行」**。\n\n"
                "- 厚度 6.8mm / 重量 27g，是同级最薄最轻；\n"
                "- 电池约 350mAh，全开功能约 6 天，是长续航款的约 1/2.5；\n"
                "- 保留了完整健康监测，并独享 30 秒 16 项的一键体检。\n\n"
                "作者的结论：要戴表睡觉、在意异物感就选轻薄款，否则选长续航款。"
            ),
            "action_items": ["想清楚「是否戴表睡觉」，这一条决定选哪款"],
            "ads": [],
        },
        {
            "bvid": "BV1demo00006",
            "title": "【示例】手机系统大版本更新速览：新增了哪些功能",
            "up_name": "示例系统UP", "duration": 229, "watch": 62,
            "hour": 14, "minute": 2, "category": "科技", "evidence": "medium",
            "domain": "tech", "format": "news", "intent": "info", "depth": "skim",
            "topics": ["系统更新", "手机"],
            "one_liner": "这一版主要加了桌面 AI 入口和一堆细节手势，属于功能补齐型更新。",
            "key_points": [
                "桌面新增 AI 快捷栏，可直接语音对话",
                "下滑手势可分流到通知中心 / 控制中心 / 搜索",
                "支持 2D 壁纸转 3D、HEIF 批量转 JPG",
            ],
            "tags": ["系统更新", "手机", "鸿蒙"],
            "score": 6.2,
            "summary": (
                "属于**功能补齐型**更新，没有架构级变化：\n\n"
                "- AI 快捷栏是唯一有交互想象空间的一项；\n"
                "- 下滑手势分流、壁纸 3D 化、闹钟轮班制、游戏弹幕通知都是细节改进。\n\n"
                "> 只看了约 1 分钟（总长 3 分 49 秒），后半段相机与性能部分未覆盖。"
            ),
            "action_items": [],
            "ads": [],
        },
        {
            "bvid": "BV1demo00007",
            "title": "【示例】入侵物种治理实录：一窝灭杀前后对比",
            "up_name": "示例科普UP", "duration": 505, "watch": 424,
            "hour": 19, "minute": 50, "category": "科学", "evidence": "strong",
            "domain": "science", "format": "documentary", "intent": "info", "depth": "medium",
            "topics": ["生物防治", "入侵物种", "田间记录"],
            "one_liner": "薄膜覆盖 + 药剂灌穴闷一夜，只死了约三分之二，兑水淋灌效果更好。",
            "key_points": [
                "覆盖能减少药剂散失，但灭杀率仅约 2/3",
                "干湿两用药粉兑水淋灌比单纯喷洒更彻底",
                "视频缺少对危险方法的安全警示",
            ],
            "tags": ["生物防治", "科普", "田间记录"],
            "score": 5.6,
            "summary": (
                "## 方法\n\n先用薄膜把巢穴整个盖住，再用细管把药剂灌进洞里，闷一夜后挖开观察。\n\n"
                "## 结果\n\n- 约 **2/3 死亡，1/3 存活**，说明单一方法不够彻底；\n"
                "- 作者自评：药粉兑水淋灌「一淋到就挂」，比喷洒更有效。\n\n"
                "## 提醒\n\n入侵物种叮咬危险，实际处理建议联系专业防治，"
                "视频里那些危险做法不要模仿。"
            ),
            "action_items": [],
            "ads": [],
        },
        {
            "bvid": "BV1demo00008",
            "title": "【示例】四级听力第一讲：题型、分值占比与做题技巧",
            "up_name": "示例英语UP", "duration": 1860, "watch": 1500,
            "hour": 22, "minute": 26, "category": "教育", "evidence": "strong",
            "domain": "education", "format": "course", "intent": "learn", "depth": "deep",
            "topics": ["四级", "英语听力", "应试方法"],
            "one_liner": "三个题型的分值分配，以及「听写 + 跟读」这套真正能提分的训练法。",
            "key_points": [
                "新闻 7 题、长对话 2×4 题，各占 1%；篇章题每题 2%",
                "只有选项没有题干，需要靠选项预判问题",
                "训练核心是听写 + 跟读，而不是刷题技巧",
            ],
            "tags": ["四级", "英语听力", "学习方法"],
            "score": 8.2,
            "summary": (
                "## 题型与分值\n\n"
                "| 题型 | 数量 | 每题占比 |\n| --- | --- | --- |\n"
                "| 新闻 | 7 题 | 1% |\n| 长对话 | 2 段 × 4 题 | 1% |\n| 篇章 | 若干 | **2%** |\n\n"
                "关键结论：**篇章题单题分值最高**，前面没进入状态也别慌。\n\n"
                "## 训练方法\n\n1. **听写**：逐句写下来，逼自己抓清音素与连读；\n"
                "2. **跟读**：用原声跟读，模仿语调与节奏。\n\n"
                "方法比技巧多，态度实在。"
            ),
            "action_items": ["用自己的真题做 1 次「只听写新闻部分」的练习"],
            "ads": [],
        },
        {
            "bvid": "BV1demo00009",
            "title": "【示例】城市观察纪录：一个细节做得很极致的国家",
            "up_name": "示例纪录UP", "duration": 555, "watch": 120,
            "hour": 16, "minute": 48, "category": "生活", "evidence": "weak",
            "domain": "life", "format": "documentary", "intent": "info", "depth": "skim",
            "topics": ["城市观察", "日本", "城市设计"],
            "one_liner": "从街道设施的设计细节切入，讲城市管理里的巧思。",
            "key_points": [
                "字幕轨内容与标题不符，已按规则丢弃",
                "仅有标题、简介与标签可用",
                "属纪录类短片",
            ],
            "tags": ["城市观察", "纪录", "城市设计"],
            "score": None,
            "summary": (
                "**这条演示「字幕不可信」时怎么处理。**\n\n"
                "抓取时发现该视频返回的字幕轨内容与标题完全无关，系统判定为错轨并丢弃，"
                "没有用错误内容去生成总结。已知信息只有标题、UP 主、时长与标签。\n\n"
                "要真正总结这条，需要打开原视频，或用本地视频源走「关键帧采样」通道。"
            ),
            "action_items": [],
            "ads": [],
        },
        {
            "bvid": "BV1demo00010",
            "title": "【示例】深夜宵夜：油麦菜蘸奶油是什么味道",
            "up_name": "示例吃播UP", "duration": 232, "watch": 195,
            "hour": 23, "minute": 10, "category": "美食", "evidence": "weak",
            "domain": "food", "format": "showcase", "intent": "relax", "depth": "skim",
            "topics": ["吃播", "宵夜", "助眠"],
            "one_liner": "一条纯吃播：几乎没有解说，属于助眠型内容。",
            "key_points": ["全程只有零星几个词", "创意点只是「油麦菜蘸奶油」这种反差吃法"],
            "tags": ["吃播", "宵夜"],
            "score": 1.5,
            "summary": (
                "3 分 52 秒的宵夜吃播，几乎没有实质解说，字幕覆盖率仅 15%"
                "（大部分时间在咀嚼）。\n\n**属于陪伴/助眠型内容，不提供知识增量。**"
            ),
            "action_items": [],
            "ads": [],
        },
        {
            "bvid": "BV1demo00011",
            "title": "【示例】家庭情景短剧：妈妈突击检查我的房间",
            "up_name": "示例生活UP", "duration": 606, "watch": 49,
            "hour": 21, "minute": 51, "category": "娱乐", "evidence": "medium",
            "domain": "entertainment", "format": "entertainment", "intent": "relax", "depth": "skim",
            "topics": ["家庭", "代际冲突", "生活段子"],
            "one_liner": "母女互怼式的生活段子，冲突点是作息、收拾房间与婚恋期待。",
            "key_points": [
                "形式是家庭情景剧，不是纪实",
                "矛盾核心：生活习惯与代际期待",
                "有共鸣、有传播性，但不提供解决方案",
            ],
            "tags": ["家庭", "代际冲突", "生活段子"],
            "score": 3.0,
            "summary": (
                "典型的生活段子：一边是「勤俭持家」的旧脚本，一边是"
                "「我的生活方式我做主」的新脚本。\n\n"
                "有共鸣、有传播性，但本质是表演化的家庭矛盾。"
            ),
            "action_items": [],
            "ads": [],
        },
        {
            "bvid": "BV1demo00012",
            "title": "【示例】独立游戏开发日志 07：把存档系统重写了一遍",
            "up_name": "示例游戏UP", "duration": 1100, "watch": 760,
            "hour": 19, "minute": 28, "category": "游戏", "evidence": "strong",
            "domain": "game", "format": "story", "intent": "relax", "depth": "medium",
            "topics": ["独立游戏", "开发日志", "存档设计"],
            "one_liner": "开发日志第七期：因为旧存档结构太脆，决定重写序列化层。",
            "key_points": [
                "旧存档把运行时对象直接序列化，一改字段就崩",
                "重写为显式 DTO + 版本号迁移",
                "顺便加了自动备份，避免玩家进度丢失",
            ],
            "tags": ["独立游戏", "开发日志", "游戏设计"],
            "score": 7.0,
            "summary": (
                "## 为什么重写\n\n旧实现直接把运行时对象丢给序列化器，"
                "一改字段结构，老存档就全废。\n\n"
                "## 怎么改的\n\n1. 定义显式的 DTO，与运行时对象解耦；\n"
                "2. 存档带上 `version` 字段，读取时按版本做迁移；\n"
                "3. 每次写入前自动备份上一份存档。\n\n"
                "对做独立游戏的人来说，这套思路可以直接抄。"
            ),
            "action_items": ["给自己的项目加一个存档版本号与迁移入口"],
            "ads": [],
        },
    ]

    events, metas, digests, tags = [], {}, {}, {}
    for idx, v in enumerate(videos):
        view_at = _ts(tz, day, v["hour"], v["minute"])
        aid = 900000 + idx
        events.append({
            "bvid": v["bvid"], "aid": aid, "title": v["title"], "up_name": v["up_name"],
            "up_mid": 800000 + idx, "cover_url": "", "duration": v["duration"],
            "video_time": v["watch"], "view_at": view_at, "local_date": date,
            "progress": v["watch"], "event_type": "archive", "raw": None,
        })
        metas[v["bvid"]] = {
            "bvid": v["bvid"], "aid": aid, "title": v["title"], "up_name": v["up_name"],
            "up_mid": 800000 + idx, "cover_url": "", "duration": v["duration"],
            "pubdate": view_at - 86400, "desc": "这是一条虚构的演示数据，仅用于展示界面效果。",
            "tags": v["tags"], "category": v["category"],
            "stat": {"view": 48000 + idx * 3100, "like": 2100, "favorite": 900,
                     "coin": 320, "reply": 150, "danmaku": 700},
            "pages": [], "cid": 1000 + idx,
        }
        digests[v["bvid"]] = {
            "status": "done", "one_liner": v["one_liner"], "summary": v["summary"],
            "key_points": v["key_points"], "tags": v["tags"], "category": v["category"],
            "quality_score": v["score"], "sentiment": "正面",
            "action_items": v["action_items"], "ads": v["ads"],
            "visual": {
                "overall": "讲解配演示画面" if v["evidence"] != "weak" else "屏幕录制",
                "frame_count": 8 if v["evidence"] != "weak" else 4,
                "evidence_quality": v["evidence"],
            },
            "watch_minutes": round(v["watch"] / 60, 1),
            "token_usage": {"total_tokens": 1800}, "error": "",
        }
        tags[v["bvid"]] = {
            "domain": v["domain"], "domain_confidence": 0.95,
            "format": v["format"], "format_confidence": 0.9,
            "intent": v["intent"], "depth": v["depth"],
            "topics": v["topics"], "source": "manual",
            "rule_hint": {"domain": v["domain"], "format": v["format"]},
        }

    daily = {
        "status": "done", "stats": {},
        "overview_md": (
            "# 今日概览\n\n"
            f"昨天你看了 {len(videos)} 条视频，约 "
            f"{sum(v['watch'] for v in videos) // 60} 分钟。主要分成两条线：\n\n"
            "1. **技术实现线**——检索增强生成、前端性能、插件开发。三条都在讲"
            "「怎么把已有系统做得更好」，共同点是**先量化再动手**。\n"
            "2. **信息与放松线**——宏观经济、物种治理、吃播、家庭短剧。前两条是"
            "「长内容看一半」，后两条是纯粹的睡前消遣。\n\n"
            "## 值得记住的结论\n\n"
            "- 检索系统的精度提升主要来自**重排**，而不是换更大的向量模型；\n"
            "- 四个技术视频里，有三个都强调「没有度量就没有优化」——这大概是昨天"
            "最值得带走的一句话；\n"
            "- 宏观那期只看了约三分之一，关于具体指标的结论还没听到，建议补完再下判断。\n\n"
            "## 时间与精力\n\n"
            "上午 9-10 点有一段完整的两小时（三条技术内容），是当天最专注的时段；"
            "晚上 19 点以后切成了 5 条短内容，更像是在放松而不是学习。\n\n"
            "## 明天可以更聪明地看\n\n"
            "1. 四级听力那条是当天唯一「课程型」内容，建议给它一个完整的时间块，"
            "而不是夹在睡前。\n"
            "2. 宏观那期还剩约 19 分钟，补完它，别只记住半截结论。\n"
            "3. 想吃播类内容就干脆一点，别一条接一条地刷。\n"
        ),
        "themes": [
            {"name": "工程实现与优化", "items": ["检索系统", "前端性能", "插件开发"],
             "insight": "三个技术内容指向同一套方法论：先建立度量，再谈优化。"},
            {"name": "长期决策输入", "items": ["宏观经济", "智能手表横评"],
             "insight": "一个在判断周期位置，一个在判断要不要买，都是「决策型观看」。"},
            {"name": "睡前放松", "items": ["宵夜吃播", "家庭短剧", "开发日志"],
             "insight": "低信息、强情绪或强叙事，属于典型的睡前消遣。"},
        ],
        "insights": [
            {"type": "收获", "text": "「没有度量就没有优化」这句话，在三个技术视频里被反复验证。"},
            {"type": "疑问", "text": "重排模型的开销在实际业务里是否可接受？视频没展开。"},
            {"type": "提醒", "text": "宏观那期只看了三分之一，结论不完整。"},
            {"type": "提醒", "text": "晚上 19 点后连开 5 条短内容，有效观看不到 20 分钟，注意力被切得很碎。"},
        ],
        "trends": {
            "md": (
                "近两周你的观看重心从「泛知识科普」逐步转向「工程实现细节」，"
                "平均单条观看时长从 8 分钟上升到 20 分钟，说明投入在变深。"
                "同时「财经宏观」的出现频率下降了约一半。"
            ),
            "new_topics": ["RAG", "前端性能"],
            "fading_topics": ["泛知识科普"],
            "consistency": "工作日保持每天 45-60 分钟的稳定投入，周末更零散。",
        },
        "token_usage": {"total_tokens": 26000}, "error": "",
    }

    for bvid, chapters in DEMO_CHAPTERS.items():

        if bvid in digests:

            digests[bvid]["chapters"] = chapters


    return {"date": date, "events": events, "metas": metas,
            "digests": digests, "tags": tags, "daily": daily}
