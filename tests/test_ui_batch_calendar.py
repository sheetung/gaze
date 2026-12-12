"""生成日报的区间日历要把「已有日报」的日期标出来。

用户反馈：单日日历能看出哪天生成过，但批量弹窗里的日历看不出来。
这里锁住三件事：渲染时打标记、样式可见、底部有图例。
"""

import pathlib
from ui_source import panel_source as _panel_source, panel_root as _panel_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = _panel_source()
HTML = UI


def _rp_render() -> str:
    start = HTML.index("function rpRender()")
    return HTML[start:HTML.index("\n}", start)]


def test_batch_calendar_marks_dates_that_already_have_a_digest():
    body = _rp_render()
    assert "S.dates" in body
    assert "has_digest" in body
    assert 'cls += " has-digest"' in body


def test_digest_marker_is_a_visible_but_neutral_tint():
    # 用中性色，避免和「区间选中」的粉色底混淆
    assert ".rangepop .rp-day.has-digest{" in HTML
    rule = HTML[HTML.index(".rangepop .rp-day.has-digest{"):]
    rule = rule[: rule.index("}")]
    assert "color-mix" in rule
    assert "var(--text)" in rule
    # 选中/区间高亮仍然优先
    assert ".rangepop .rp-day.edge{background:var(--accent)!important" in HTML
    assert ".rangepop .rp-day.inrange{background:var(--accent-soft)!important" in HTML


def test_batch_calendar_has_a_legend():
    assert 'class="rp-legend"' in HTML
    assert "已生成" in HTML and "rp-legend" in HTML
