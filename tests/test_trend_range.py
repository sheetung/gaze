"""趋势页顶部统计区间：今天 / 24h / 7 天 / 30 天 / 全部 / 自定义。"""

import pathlib

import pytest

from gaze.store import Store, WatchEvent
from ui_source import panel_source as _panel_source, panel_root as _panel_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = _panel_source()
HTML = UI


def _seed(store: Store, rows):
    events = []
    for i, (date, minutes) in enumerate(rows):
        events.append(WatchEvent(
            bvid=f"BV1range{i:03d}", aid=i, title=f"t{i}", up_name="u", up_mid=1,
            cover_url="", duration=minutes * 60, video_time=minutes * 60,
            view_at=1_700_000_000 + i, local_date=date, progress=minutes * 60,
        ))
    store.upsert_events(events)


@pytest.fixture
def store(tmp_path):
    from gaze.config import load_config

    cfg = load_config(overrides={"general": {"data_dir": str(tmp_path / "d")}})
    cfg.ensure_dirs()
    s = Store(cfg.db_path)
    _seed(s, [("2026-12-01", 30), ("2026-12-02", 60), ("2026-12-05", 15)])
    yield s
    s.close()


def test_stats_between_only_counts_the_requested_window(store):
    got = store.stats_between("2026-12-01", "2026-12-02")
    assert got["days_with_data"] == 2
    assert got["videos"] == 2
    assert got["minutes"] == pytest.approx(90.0)
    assert [d["date"] for d in got["dates"]] == ["2026-12-01", "2026-12-02"]


def test_stats_between_single_day_and_empty_window(store):
    one = store.stats_between("2026-12-05", "2026-12-05")
    assert one["days_with_data"] == 1 and one["minutes"] == pytest.approx(15.0)

    empty = store.stats_between("2026-11-01", "2026-11-30")
    assert empty["dates"] == [] and empty["videos"] == 0 and empty["minutes"] == 0


def test_stats_between_reports_digest_state(store):
    got = store.stats_between("2026-12-01", "2026-12-05")
    assert all(d["has_digest"] is False for d in got["dates"])
    store.save_daily_digest("2026-12-02", {"stats": {}, "overview_md": "x"})
    again = store.stats_between("2026-12-01", "2026-12-05")
    flags = {d["date"]: d["has_digest"] for d in again["dates"]}
    assert flags["2026-12-02"] is True


def test_ui_offers_all_six_ranges_with_7d_default():
    for key in ("today", "24h", "7d", "30d", "all", "custom"):
        assert f'"{key}"' in HTML
    assert 'range: "7d"' in HTML
    assert "function trendRangeBar(" in HTML
    assert "function loadTrendStats(" in HTML
    assert "function renderTrendBody(" in HTML


def test_heatmap_is_decoupled_from_the_selected_range():
    # 热力图固定取最近一年，不跟着区间变
    assert "TREND.heat" in HTML
    assert "trendHeatmap(TREND.heat.length || TREND.heatError ? TREND.heat : data)" in HTML
    assert "不随上方区间变化" in HTML


def test_custom_range_opens_a_popover_calendar():
    """点「自定义」弹出日历，选完两天后按钮上显示范围。"""
    assert 'id="statRangePop"' in HTML
    assert "function openStatRange(" in HTML
    assert "function srPick(" in HTML
    assert "function srRender(" in HTML
    # 不再有内联的日期输入框
    assert 'id="rangeFrom"' not in HTML and 'id="rangeApply"' not in HTML
    # 选满两天即应用并关闭
    assert "if (SR.clicks.length === 2)" in HTML
    assert 'TREND.range = "custom"' in HTML


def test_custom_button_label_shows_the_chosen_range():
    assert 'TREND.customFrom.slice(5) + " ~ " + TREND.customTo.slice(5)' in HTML


def test_popover_stays_inside_the_viewport_and_avoids_the_button():
    assert "r.right - w" in HTML          # 右对齐按钮，不遮挡
    assert "window.innerHeight - 12" in HTML
