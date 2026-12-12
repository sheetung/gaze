"""运行日志已独立成左侧「日志」页，别再塞回日报里。"""

import pathlib
from ui_source import panel_source as _panel_source, panel_root as _panel_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = _panel_source()
HTML = UI


def test_nav_has_logs_between_profile_and_settings():
    import re
    nav = HTML[HTML.index('<nav class="nav">'):HTML.index("</nav>")]
    order = re.findall(r'data-view="([a-z]+)"', nav)
    assert order == ["report", "trend", "profile", "logs", "settings"], order
    assert "日志" in nav


def test_logs_live_in_their_own_view_not_the_report():
    assert 'id="view-logs"' in HTML
    report_start = HTML.index('id="view-report"')
    report_end = HTML.index('id="view-trend"')
    assert "logBox" not in HTML[report_start:report_end]
    logs_start = HTML.index('id="view-logs"')
    logs_end = HTML.index('id="view-settings"')
    assert "logBox" in HTML[logs_start:logs_end]
    assert "llmUsageKpi" in HTML[logs_start:logs_end]


def test_switching_to_logs_refreshes_and_routes():
    assert "if(name===\"logs\") refreshLogs();" in HTML
    assert "function refreshLogs()" in HTML
    assert 'h==="logs"' in HTML
