"""通用字幕质量规则、旧导入及阈值的回归测试。"""

import pytest

from gaze.core import quality
from gaze.fetch import bilibili


def test_provider_reexports_core_rules():
    assert bilibili._coverage_ratio is quality.coverage_ratio
    assert bilibili.timeline_mismatch is quality.timeline_mismatch
    assert bilibili.title_needles is quality.title_needles
    assert bilibili.relevance_score is quality.relevance_score
    assert bilibili.text_similarity is quality.text_similarity
    assert bilibili.RELEVANCE_MIN == quality.RELEVANCE_MIN == 0.12


@pytest.mark.parametrize(('duration', 'last_allowed'), [(60, 65), (600, 612), (1660, 1690)])
def test_timeline_tolerance(duration, last_allowed):
    assert quality.timeline_mismatch([{'end': str(last_allowed)}], duration) == ''
    for key in ('start', 'end'):
        assert quality.timeline_mismatch([{key: last_allowed + 0.01}], duration) == '字幕时间轴超出视频时长'


def test_timeline_unknown_duration_and_invalid_segments():
    assert quality.timeline_mismatch([{'end': 3659}], 0) == ''
    assert quality.timeline_mismatch([{'end': 3659}], 1660) == '字幕时间轴超出视频时长'
    assert quality.timeline_mismatch([None], 1660) == '字幕时间轴异常'
    assert quality.timeline_mismatch([{'start': 'oops'}], 1660) == '字幕时间轴异常'


def test_coverage_merges_overlaps_and_uses_track_end():
    assert quality.coverage_ratio([]) == 0
    assert quality.coverage_ratio([{'start': 0, 'end': 0}]) == 0
    assert quality.coverage_ratio([{'start': 1, 'end': 4}, {'start': 3, 'end': 6},
                                   {'start': 8, 'end': 9}]) == 0.6667


def test_relevance_tokens_and_window():
    assert quality.title_needles('显卡测试GPU 123 哈哈哈', ['显卡', 'gpu']) == ['显卡测试', '显卡', '测试', 'gpu']
    assert quality.relevance_score('显卡', [], '显卡') is None
    assert quality.relevance_score('显卡测试GPU', [], 'gpu') == 0.25
    assert quality.relevance_score('显卡测试GPU', [], 'x' * 2000 + '显卡测试') == 0
    assert quality.relevance_score('显卡', ['tag%02d' % i for i in range(40)], 'tag39') == 0


def test_similarity_uses_character_sets_and_truncated_input():
    assert quality.text_similarity('', '甲') == 0
    assert quality.text_similarity('甲甲乙', '乙丙') == pytest.approx(1 / 3)
    assert quality.text_similarity('甲' * 4000 + '乙', '甲') == 1
