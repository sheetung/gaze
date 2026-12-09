"""趋势页的核心要素：KPI、指标切换、悬停明细、铺满宽度的热力图。"""

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = ROOT / "gaze" / "web" / "ui.html"
HTML = UI.read_text(encoding="utf-8")


def test_trend_has_kpi_cards_and_empty_state():
    assert "function trendKpis(" in HTML
    assert 'class="kpi-row"' in HTML
    for label in ("覆盖天数", "总时长", "日均", "单日峰值"):
        assert label in HTML
    assert "还没有数据" in HTML


def test_trend_chart_supports_hover_details():
    for anchor in ('id="tcWrap"', 'id="tcTip"', 'id="tcZones"'):
        assert anchor in HTML
    assert "function bindTrendChart(" in HTML
    assert "function trendTipHtml(" in HTML
    assert "mouseenter" in HTML


def test_trend_metric_can_switch_between_minutes_and_videos():
    assert 'data-metric="minutes"' in HTML and 'data-metric="videos"' in HTML
    assert "TREND.metric" in HTML


def test_weekday_distribution_is_removed():
    assert "weekdayBars" not in HTML
    assert "一周分布" not in HTML


def test_heatmap_is_a_year_view_that_fills_width_with_hover():
    assert "function trendHeatmap(" in HTML
    assert "var WEEKS = 53" in HTML
    # 用 1fr 列宽铺满容器，行高固定，格子接近正方形
    assert "grid-auto-columns:1fr" in HTML
    assert "grid-template-rows:repeat(7,18px)" in HTML
    # 悬停提示：日期 + 条数 + 总时长
    assert 'id="hmTip"' in HTML
    assert "function bindHeatmap(" in HTML
    assert "总时长" in HTML
    assert "无记录" in HTML
    # 点击有数据的日子跳到当天日报
    assert 'jumpToDate(cell.dataset.date)' in HTML
