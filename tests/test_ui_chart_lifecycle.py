"""加深色主题下图表重绘的回归测试（不跑浏览器，检查调用顺序即可）。"""
from pathlib import Path
from ui_source import panel_source as _panel_source

UI = _panel_source()


def test_theme_switch_redraws_mounted_charts():
    start = UI.index("function applyTheme(")
    body = UI[start:UI.index("\n}", start)]
    assert "redrawChartsForTheme" in body


def test_redraw_covers_the_current_view_only():
    start = UI.index("function redrawChartsForTheme(")
    body = UI[start:UI.index("\n}", start)]
    assert "S.view" in body or "current" in body
    assert "renderTrend" in body


def test_charts_are_swept_before_mounting():
    start = UI.index("function ecMount(")
    body = UI[start:start + 1200]
    assert "ecSweep" in body
    assert "isConnected" in UI
    assert "disconnect" in UI


def test_no_svg_fallback_chart_left():
    """旧 SVG 趋势图已被 ECharts 取代，避免两套图表并存。"""
    assert "function trendChart(" not in UI
    assert "function donutChart(" not in UI


def test_theme_switch_reuses_cached_profile():
    """在画像页切换明暗主题应直接复用 S.profile 缓存重绘，而非重复请求接口。"""
    assert "function drawProfile(" in UI
    start = UI.index("function redrawChartsForTheme(")
    body = UI[start:UI.index("\n}", start)]
    assert "drawProfile(S.profile)" in body
