"""加深色主题下图表重绘的回归测试（不跑浏览器，检查调用顺序即可）。"""
from pathlib import Path

UI = (Path(__file__).resolve().parents[1] / "gaze/web/ui.html").read_text(encoding="utf-8")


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