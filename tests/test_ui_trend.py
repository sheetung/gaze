"""趋势页的核心要素：KPI、可切换指标、悬停明细、周分布、热力图、明细跳转。"""

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = ROOT / "gaze" / "web" / "ui.html"
HTML = UI.read_text(encoding="utf-8")


def _render_trend() -> str:
    start = HTML.index("function renderTrend(){")
    return HTML[start:HTML.index("\n}\n", start)]


def test_trend_has_kpi_cards_and_empty_state():
    assert "function trendKpis(" in HTML
    assert "class=\"kpi-row\"" in HTML
    for label in ("覆盖天数", "总时长", "日均", "单日峰值"):
        assert label in HTML
    assert "还没有数据" in HTML


def test_trend_chart_supports_hover_details():
    assert 'id="tcWrap"' in HTML and 'id="tcTip"' in HTML and 'id="tcZones"' in HTML
    assert "function bindTrendChart(" in HTML
    assert "mouseenter" in HTML
    # 提示里要能看到条数/时长/已总结/日报
    for row in ("条数", "时长", "已总结", "日报"):
        assert row in HTML
    assert "function trendTipHtml(" in HTML


def test_trend_metric_can_switch_between_minutes_and_videos():
    assert 'data-metric="minutes"' in HTML and 'data-metric="videos"' in HTML
    assert "TREND.metric" in HTML


def test_trend_has_weekday_distribution_and_heatmap():
    assert "function weekdayBars(" in HTML
    assert "function trendHeatmap(" in HTML
    assert "hm-cell" in HTML
    # 点热力格子或表格行可直接跳到那天的日报
    assert "function jumpToDate(" in HTML
    assert "jumpToDate(el.dataset.date)" in HTML


def test_trend_axis_labels_stay_compact():
    assert 'Math.round(gv) + " 分"' in HTML
