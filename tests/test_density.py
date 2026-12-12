"""测试混合信息密度评分（70% 本地算法 + 30% 大模型语义分）。"""

from __future__ import annotations

import asyncio
import json

from gaze.config import load_config
from gaze.llm.client import LLMResponse, Usage
from gaze.summarize.density import compute_density
from gaze.summarize.video import VideoSummarizer
from gaze.transcript.pipeline import Transcript


def test_density_distinguishes_high_density_from_repetitive_water():
    dense_text = (
        "今天分析 PyTorch 2.4 与 CUDA 12.4 在 FlashAttention-2 上的吞吐对比，"
        "实测 batch=32、seq_len=4096 时显存占用降低 38.5%，P99 延迟从 142ms 降到 68ms。"
        "关键技巧是启用 torch.compile 与 FP8 量化，同时避免 host-device 同步阻塞。"
    ) * 3
    water_text = ("哈哈哈哈兄弟们然后就是那个其实吧兄弟们一键三连点赞投币哈哈哈哈" * 15)

    high = compute_density(
        text=dense_text,
        key_points=["显存降低38.5%", "P99降到68ms", "启用torch.compile", "使用FP8量化", "减少同步阻塞"],
        action_items=["升级PyTorch 2.4", "开启compile"],
        chapters=[{"t": "0:00", "title": "背景"}, {"t": "1:00", "title": "基准测试"}, {"t": "2:00", "title": "FP8调优"}, {"t": "3:00", "title": "总结"}],
        evidence_quality="strong",
        llm_score=8.0,
    )
    low = compute_density(
        text=water_text,
        key_points=["聊天"],
        action_items=[],
        chapters=[],
        ads=[{"ts": "1:00", "why": "推广"}],
        evidence_quality="strong",
        llm_score=4.0,
    )
    assert high["score"] > low["score"] + 3.0
    assert high["mode"] == "hybrid"
    assert high["score"] == round(0.7 * high["local_score"] + 0.3 * 8.0, 1)


def test_density_caps_weak_evidence_at_five():
    res = compute_density(
        text="",
        key_points=["结论1", "结论2", "结论3", "结论4", "结论5"],
        action_items=["行动1", "行动2"],
        chapters=[],
        evidence_quality="weak",
        llm_score=9.5,
    )
    assert res["local_score"] <= 5.0
    assert res["score"] <= 5.0


def test_summarizer_attaches_hybrid_density_and_breakdown():
    class _StubLLM:
        def __init__(self):
            self.settings = load_config().llm

        async def chat_json(self, messages, **kwargs):
            payload = {
                "one_liner": "实测性能提升 40%",
                "summary": "详细解释原理",
                "key_points": ["要点1", "要点2", "要点3", "要点4"],
                "chapters": [{"t": "0:00", "title": "开头"}, {"t": "1:00", "title": "结尾"}],
                "tags": ["Python"],
                "category": "技术",
                "quality_score": 8.0,
                "sentiment": "正面",
                "action_items": ["应用参数"],
                "evidence_quality": "strong",
                "claims_to_verify": [],
            }
            return payload, LLMResponse(text=json.dumps(payload), usage=Usage(10, 10))

    llm = _StubLLM()
    tr = Transcript(
        bvid="BV1demo411c7m",
        source="cc",
        text="详细讲解 Python 3.13 asyncio 性能优化原理与 40% 吞吐提升测试结果，包含完整 benchmark 参数。" * 2,
        coverage=0.9,
    )
    res = asyncio.run(VideoSummarizer(llm, llm.settings).summarize(
        meta={"title": "Python 性能优化", "duration": 300},
        transcript=tr,
    ))
    assert "density" in res.visual
    assert res.visual["density"]["mode"] == "hybrid"
    assert res.quality_score == res.visual["density"]["score"]
