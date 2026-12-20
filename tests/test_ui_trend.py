"""趋势页的核心要素：KPI、指标切换、悬停明细、铺满宽度的热力图。"""

import pathlib
from ui_source import panel_source as _panel_source, panel_root as _panel_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = _panel_source()
HTML = UI


def test_trend_has_kpi_cards_and_empty_state():
    assert "function trendKpis(" in HTML
    assert 'class="kpi-row"' in HTML
    for label in ("有记录天数", "总时长", "日均", "单日峰值"):
        assert label in HTML
    assert "这个区间还没有观看记录" in HTML


def test_trend_chart_supports_hover_details():
    # 趋势主图已从自绘 SVG 升级为 ECharts：挂载点 + 悬停 tooltip + 点击跳日期
    assert 'id="ecTrend"' in HTML
    assert "function ecMountTrend(" in HTML
    assert 'trigger: "axis"' in HTML
    assert "axisPointer" in HTML
    assert "jumpToDate(" in HTML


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


def test_heatmap_always_ends_on_today_and_supports_today_without_record():
    code = HTML[HTML.index('function trendHeatmap('):HTML.index('function layoutHeatmap(')]
    assert 'byDate[d.date] = d' in code
    assert 'var endStr = (S.today && S.today)' in code
    assert 'fmtDay(new Date())' in code
    assert 'future: key > (S.today || key)' in code
    # 当天有记录时，格子必须有 has 与对应等级
    assert 'rec ? Math.min(4, Math.max(1, Math.ceil((rec.minutes || 0) / max * 4))) : 0' in code


def test_heatmap_request_refreshes_and_reports_failure():
    code = HTML[HTML.index('function loadTrendStats('):HTML.index('function jumpToDate(')]
    assert 'api(heatUrl).catch' in code
    assert 'TREND.heatError' in code
    assert '全年热力图加载失败' in code
    assert 'TREND.data = (res[0].dates || [])' in code
    assert 'TREND.heat = res[1].dates || []' in code
    # 不再复用旧的 TREND.heat 结果
    assert 'TREND.heat.length ? Promise.resolve' not in code


def test_trend_range_dates_use_local_format():
    code = HTML[HTML.index('function trendRangeDates('):HTML.index('function trendRangeBar(')]
    assert 'fmtDay(new Date())' in code
    assert 'fmtDay(d)' in code


def test_trend_refreshes_when_returning_to_page():
    assert 'refreshOnReturn' in HTML
    assert 'visibilitychange' in HTML
    assert 'window.addEventListener("focus"' in HTML


def test_heatmap_scales_with_width_and_becomes_draggable():
    assert "function layoutHeatmap(" in HTML
    assert "layoutHeatmap();" in HTML          # 渲染后调用
    # 按容器宽度计算，且有最小/最大尺寸
    assert "main.clientWidth" in HTML
    assert "Math.max(9, Math.min(18, cell))" in HTML
    assert "grid.style.gridAutoColumns" in HTML
    # 放不下时可横向滚动
    assert "main.classList.toggle(\"scrollable\", overflow)" in HTML
    assert ".hmx-main{overflow-x:auto" in HTML


def test_mobile_layout_rules_exist():
    # 小节标题不竖排、导航不换行、表格可横向滚动
    assert ".nav-item{white-space:nowrap}" in HTML
    assert ".sec-head h2{white-space:nowrap}" in HTML
    assert "#trend .prose{overflow-x:auto" in HTML
    assert "#trend table{min-width:520px}" in HTML
