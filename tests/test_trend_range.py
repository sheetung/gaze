"""趋势页顶部统计区间：今天 / 24h / 7 天 / 30 天 / 全部 / 自定义。"""

import pathlib

import pytest

from gaze.store import Store, WatchEvent

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = ROOT / "gaze" / "web" / "ui.html"
HTML = UI.read_text(encoding="utf-8")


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
    assert "trendHeatmap(TREND.heat.length ? TREND.heat : data)" in HTML
    assert "不随上方区间变化" in HTML


def test_custom_range_inputs_are_capped_at_today():
    assert 'id="rangeFrom"' in HTML and 'id="rangeTo"' in HTML
    assert '(S.today || "") + \'">\'' in HTML
