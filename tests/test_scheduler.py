"""内置定时调度：时间计算、线程生命周期、防重入与防重复触发。

零新增依赖——只验证标准库实现的行为，不碰真实网络与 LLM。
"""

import json
import pathlib
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from gaze.config import ScheduleSettings, load_config
from gaze.scheduler import (
    DailyScheduler,
    compute_next_run,
    normalize_days,
    parse_time_of_day,
    target_date_for,
)
from gaze.store import Store

SH = ZoneInfo("Asia/Shanghai")
UTC = ZoneInfo("UTC")


def at(year, month, day, hour=0, minute=0, tz=SH):
    return datetime(year, month, day, hour, minute, tzinfo=tz)


# ---------------- compute_next_run ----------------
def test_disabled_schedule_has_no_next_run():
    assert compute_next_run(at(2026, 12, 12, 7, 0), ScheduleSettings(enabled=False), SH) is None


def test_same_day_when_time_still_ahead():
    settings = ScheduleSettings(enabled=True, time="08:00")
    assert compute_next_run(at(2026, 12, 12, 7, 30), settings, SH) == at(2026, 12, 12, 8, 0)


def test_rolls_to_tomorrow_once_time_passed():
    settings = ScheduleSettings(enabled=True, time="08:00")
    assert compute_next_run(at(2026, 12, 12, 9, 0), settings, SH) == at(2026, 12, 13, 8, 0)


def test_exact_time_counts_as_passed():
    settings = ScheduleSettings(enabled=True, time="08:00")
    assert compute_next_run(at(2026, 12, 12, 8, 0), settings, SH) == at(2026, 12, 13, 8, 0)


def test_weekday_filter_skips_non_target_days():
    # 2026-12-12 是周六；只要周一与周五 → 下一次是周一
    settings = ScheduleSettings(enabled=True, time="08:00", days=["mon", "fri"])
    assert compute_next_run(at(2026, 12, 12, 7, 0), settings, SH) == at(2026, 12, 14, 8, 0)


def test_weekday_filter_same_day_allowed():
    # 2026-12-11 是周五，当天 07:30 还没到点 → 就是当天 08:00
    settings = ScheduleSettings(enabled=True, time="08:00", days=["fri"])
    assert compute_next_run(at(2026, 12, 11, 7, 30), settings, SH) == at(2026, 12, 11, 8, 0)


def test_month_and_year_boundaries():
    settings = ScheduleSettings(enabled=True, time="08:00")
    assert compute_next_run(at(2026, 12, 31, 9, 0), settings, SH) == at(2027, 1, 1, 8, 0)
    assert compute_next_run(at(2026, 1, 31, 9, 0), settings, SH) == at(2026, 2, 1, 8, 0)


def test_other_timezone_changes_the_wall_clock():
    # 同一绝对时刻：上海 07:00 早于 08:00，UTC 前一日 23:00 也早于当日 08:00
    naive_moment = datetime(2026, 12, 11, 23, 0, tzinfo=UTC)
    settings = ScheduleSettings(enabled=True, time="08:00")
    assert compute_next_run(naive_moment, settings, UTC) == at(2026, 12, 12, 8, 0, tz=UTC)
    # 同一绝对时刻在上海是 12-12 07:00 → 当天 08:00 就是下一次
    assert compute_next_run(naive_moment.astimezone(SH), settings, SH) == at(2026, 12, 12, 8, 0)


def test_naive_datetime_is_treated_as_local():
    settings = ScheduleSettings(enabled=True, time="08:00")
    naive = datetime(2026, 12, 12, 7, 0)
    assert compute_next_run(naive, settings, SH) == at(2026, 12, 12, 8, 0)


def test_invalid_time_yields_none():
    assert compute_next_run(at(2026, 12, 12, 7, 0), ScheduleSettings(enabled=True, time="25:00"), SH) is None


def test_empty_days_means_every_day_on_a_sunday():
    # 2026-12-13 是周日；空 days 表示每天，次日仍是 08:00
    settings = ScheduleSettings(enabled=True, time="08:00", days=[])
    assert compute_next_run(at(2026, 12, 13, 9, 0), settings, SH) == at(2026, 12, 14, 8, 0)


def test_normalize_days_orders_and_filters():
    assert normalize_days(["fri", "Mon", "bogus", "mon"]) == ["mon", "fri"]
    assert normalize_days([]) == []
    assert normalize_days(None) == []


def test_parse_time_of_day_strict():
    assert parse_time_of_day("08:05") == (8, 5)
    assert parse_time_of_day("23:59") == (23, 59)
    for bad in ("8:00", "24:00", "08:60", "", " 08:00 pm"):
        with pytest.raises(ValueError):
            parse_time_of_day(bad)


def test_target_date_respects_target_setting():
    settings = ScheduleSettings(enabled=True, target="yesterday")
    assert target_date_for(at(2026, 12, 12, 8, 30), settings, SH) == "2026-12-11"
    settings = ScheduleSettings(enabled=True, target="today")
    assert target_date_for(at(2026, 12, 12, 8, 30), settings, SH) == "2026-12-12"


# ---------------- DailyScheduler 生命周期 ----------------
class FakeConfig:
    def __init__(self, schedule, timezone="Asia/Shanghai"):
        self.schedule = schedule
        self.timezone = timezone


def run_in_thread(scheduler, until, timeout=3.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if until():
            return True
        time.sleep(0.02)
    return False


def test_reload_wakes_the_thread_and_switches_schedule():
    calls = []
    config = {"schedule": ScheduleSettings(enabled=True, time="23:59")}
    scheduler = DailyScheduler(lambda: FakeConfig(config["schedule"]),
                               lambda settings, reason: calls.append(reason) or {"status": "ok"})
    try:
        scheduler.start()
        assert run_in_thread(scheduler, lambda: scheduler.status()["next_run"] != "")
        first = scheduler.status()["next_run"]
        config["schedule"] = ScheduleSettings(enabled=True, time="07:30")
        scheduler.reload()
        assert run_in_thread(scheduler, lambda: scheduler.status()["next_run"] != first)
        assert scheduler.status()["next_run"].endswith("07:30:00+08:00")
    finally:
        scheduler.stop()


def test_stop_returns_quickly():
    scheduler = DailyScheduler(lambda: FakeConfig(ScheduleSettings(enabled=True, time="08:00")),
                               lambda settings, reason: {"status": "ok"})
    scheduler.start()
    started = time.monotonic()
    scheduler.stop(timeout=2.0)
    assert time.monotonic() - started < 2.0
    assert scheduler.status()["next_run"] != ""  # 状态仍可读


def test_catch_up_runs_once_at_start():
    calls = []
    config = FakeConfig(ScheduleSettings(enabled=True, time="00:00", catch_up=True))
    scheduler = DailyScheduler(lambda: config,
                               lambda settings, reason: calls.append(reason) or {"status": "ok"})
    try:
        scheduler.start()
        assert run_in_thread(scheduler, lambda: calls.count("catch_up") == 1)
        assert scheduler.status()["last_status"] == "ok"
        time.sleep(0.3)
        assert calls.count("catch_up") == 1, "补跑只应执行一次"
    finally:
        scheduler.stop()


def test_catch_up_disabled_does_not_run():
    calls = []
    config = FakeConfig(ScheduleSettings(enabled=True, time="00:00", catch_up=False))
    scheduler = DailyScheduler(lambda: config,
                               lambda settings, reason: calls.append(reason) or {"status": "ok"})
    try:
        scheduler.start()
        time.sleep(0.4)
        assert "catch_up" not in calls
    finally:
        scheduler.stop()


def test_runner_error_is_recorded_not_fatal():
    def boom(settings, reason):
        raise RuntimeError("boom")

    config = FakeConfig(ScheduleSettings(enabled=True, time="00:00", catch_up=True))
    scheduler = DailyScheduler(lambda: config, boom)
    try:
        scheduler.start()
        assert run_in_thread(scheduler, lambda: scheduler.status()["last_status"] == "error")
        assert "boom" in scheduler.status()["last_error"]
    finally:
        scheduler.stop()


def test_disabled_scheduler_reports_idle_status():
    scheduler = DailyScheduler(lambda: FakeConfig(ScheduleSettings(enabled=False)),
                               lambda settings, reason: {"status": "ok"})
    status = scheduler.status()
    assert status == {"enabled": False, "next_run": "", "last_run": "",
                      "last_status": "idle", "last_error": ""}


# ---------------- 与 Web 任务的联动（防重入 / 防重复 / 补跑）----------------
@pytest.fixture
def cfg_file(monkeypatch, tmp_path):
    from gaze.config import _ENV_OVERRIDES

    for name in (*_ENV_OVERRIDES, "GAZE_REQUIRE_PANEL_AUTH", "GAZE_PUBLISH_HOST"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "config.toml"
    path.write_text('[general]\ntimezone = "Asia/Shanghai"\n'
                    '[bilibili]\nsessdata = "synthetic"\n'
                    '[llm]\napi_key = "synthetic-key"\n', encoding="utf-8")
    monkeypatch.setenv("GAZE_CONFIG_PATH", str(path))
    data = tmp_path / "data"
    data.mkdir()
    yield path
    monkeypatch.setattr(Store, "close", Store.close)


def test_scheduled_run_skips_when_a_job_is_running(cfg_file, monkeypatch):
    from gaze.web import app as webapp

    monkeypatch.setattr(webapp, "STATE", webapp.AppState())
    webapp.STATE.running = True
    settings = ScheduleSettings(enabled=True)
    result = webapp._scheduled_runner(settings, "schedule")
    assert result["status"] == "skipped"
    assert "已有任务" in result["error"]
    webapp.STATE.running = False


def test_scheduled_run_skips_without_credentials(cfg_file, monkeypatch):
    from gaze.web import app as webapp

    monkeypatch.setattr(webapp, "STATE", webapp.AppState())
    called = []
    monkeypatch.setattr(webapp, "_run_job", lambda *a, **k: called.append(a))
    cfg = webapp._load_cfg()
    monkeypatch.setattr(webapp, "_load_cfg", lambda: cfg.__class__(
        **{**cfg.__dict__, "bilibili": type(cfg.bilibili)(**{**cfg.bilibili.__dict__, "sessdata": ""})}))
    result = webapp._scheduled_runner(ScheduleSettings(enabled=True), "schedule")
    assert result["status"] == "skipped"
    assert "SESSDATA" in result["error"]
    assert not called


def test_scheduled_run_skips_when_already_done_today(cfg_file, monkeypatch):
    from gaze.web import app as webapp

    monkeypatch.setattr(webapp, "STATE", webapp.AppState())
    called = []
    monkeypatch.setattr(webapp, "_run_job", lambda *a, **k: called.append(a))
    cfg = webapp._load_cfg()
    target = webapp._scheduled_target(cfg, ScheduleSettings(enabled=True, target="yesterday"))
    store = Store(cfg.db_path)
    try:
        store.set_meta("last_scheduled_key", f"{target}:yesterday")
    finally:
        store.close()
    result = webapp._scheduled_runner(ScheduleSettings(enabled=True, target="yesterday"), "schedule")
    assert result["status"] == "skipped"
    assert not called


def test_scheduled_run_marks_meta_after_success(cfg_file, monkeypatch):
    from gaze.web import app as webapp

    monkeypatch.setattr(webapp, "STATE", webapp.AppState())

    def fake_run(dates, ingest, summarize, force, notify=True):
        monkeypatch.setattr(webapp.STATE, "last_result", {"ok": True, "error": ""})
        with webapp.STATE.lock:
            webapp.STATE.last_result = {"ok": True, "error": ""}

    monkeypatch.setattr(webapp, "_run_job", fake_run)
    settings = ScheduleSettings(enabled=True, target="yesterday")
    result = webapp._scheduled_runner(settings, "schedule")
    assert result["status"] == "ok"
    cfg = webapp._load_cfg()
    store = Store(cfg.db_path)
    try:
        target = webapp._scheduled_target(cfg, settings)
        assert store.get_meta("last_scheduled_key") == f"{target}:yesterday"
    finally:
        store.close()


def test_catch_up_skips_when_digest_already_exists(cfg_file, monkeypatch):
    from gaze.web import app as webapp

    monkeypatch.setattr(webapp, "STATE", webapp.AppState())
    called = []
    monkeypatch.setattr(webapp, "_run_job", lambda *a, **k: called.append(a))
    monkeypatch.setattr(webapp, "_has_daily_digest", lambda store, date: True)
    result = webapp._scheduled_runner(ScheduleSettings(enabled=True), "catch_up")
    assert result["status"] == "skipped"
    assert not called


def test_config_endpoint_exposes_and_hot_reloads_schedule(cfg_file, monkeypatch):
    from gaze.web import app as webapp

    monkeypatch.setattr(webapp, "STATE", webapp.AppState())
    monkeypatch.setattr(webapp, "SCHEDULER", webapp._make_scheduler())
    raw = webapp._read_raw_config()
    webapp._apply_settings({"schedule": {"enabled": True, "time": "07:15", "days": ["mon", "fri"],
                                         "target": "today", "notify": False, "catch_up": False}}, webapp._load_cfg())
    payload = webapp._config_payload(webapp._load_cfg())["schedule"]
    assert payload == {"enabled": True, "time": "07:15", "days": ["mon", "fri"],
                       "target": "today", "notify": False, "catch_up": False}
    assert "[schedule]" in cfg_file.read_text(encoding="utf-8")
    assert raw is not None


def test_invalid_schedule_time_is_rejected(cfg_file, monkeypatch):
    from gaze.config import ConfigError
    from gaze.web import app as webapp

    with pytest.raises(ConfigError):
        webapp._apply_settings({"schedule": {"time": "25:61"}}, webapp._load_cfg())
    with pytest.raises(ConfigError):
        webapp._apply_settings({"schedule": {"target": "week"}}, webapp._load_cfg())


def test_schedule_round_trips_through_backup(cfg_file, monkeypatch, tmp_path):
    from gaze import backup
    from gaze.web import app as webapp

    webapp._apply_settings({"schedule": {"enabled": True, "time": "09:45",
                                         "days": ["sat", "sun"], "catch_up": True}}, webapp._load_cfg())
    cfg = webapp._load_cfg()
    blob = backup.create(cfg, webapp._read_raw_config(), "settings")
    manifest, checked = backup.inspect(blob)
    assert manifest["settings_included"] is True
    target = tmp_path / "restored.toml"
    result = backup.restore(checked, cfg, {}, target, ["settings"])
    assert result.restored == ("settings",)
    restored = target.read_text(encoding="utf-8")
    # 备份模块自带 TOML 写出器（键为引号风格），用解析结果判断，而不是拼字符串
    import tomllib

    data = tomllib.loads(restored)
    assert data["schedule"] == {"enabled": True, "time": "09:45", "days": ["sat", "sun"],
                                "catch_up": True}


def test_catch_up_runs_the_job_when_digest_is_missing(cfg_file, monkeypatch):
    from gaze.web import app as webapp

    monkeypatch.setattr(webapp, "STATE", webapp.AppState())
    called = []

    def fake_run(dates, ingest, summarize, force, notify=True):
        called.append({"dates": dates, "ingest": ingest, "summarize": summarize,
                       "force": force, "notify": notify})
        with webapp.STATE.lock:
            webapp.STATE.last_result = {"ok": True, "error": "", "dates": dates}

    monkeypatch.setattr(webapp, "_run_job", fake_run)
    settings = ScheduleSettings(enabled=True, target="yesterday", catch_up=True, notify=False)
    result = webapp._scheduled_runner(settings, "catch_up")
    assert result["status"] == "ok"
    assert len(called) == 1
    cfg = webapp._load_cfg()
    target = webapp._scheduled_target(cfg, settings)
    assert called[0]["dates"] == [target]
    assert called[0]["notify"] is False and called[0]["force"] is False


def test_failed_job_does_not_mark_done(cfg_file, monkeypatch):
    from gaze.web import app as webapp

    monkeypatch.setattr(webapp, "STATE", webapp.AppState())

    def failing_run(dates, ingest, summarize, force, notify=True):
        with webapp.STATE.lock:
            webapp.STATE.last_result = {"ok": False, "error": "生成失败", "dates": dates}

    monkeypatch.setattr(webapp, "_run_job", failing_run)
    settings = ScheduleSettings(enabled=True)
    result = webapp._scheduled_runner(settings, "schedule")
    assert result["status"] == "error"
    cfg = webapp._load_cfg()
    store = Store(cfg.db_path)
    try:
        assert store.get_meta("last_scheduled_key") is None
    finally:
        store.close()


def test_start_is_idempotent():
    config = FakeConfig(ScheduleSettings(enabled=False))
    scheduler = DailyScheduler(lambda: config, lambda settings, reason: {"status": "ok"})
    try:
        scheduler.start()
        thread = scheduler._thread
        scheduler.start()
        assert scheduler._thread is thread, "重复 start 不应再起线程"
    finally:
        scheduler.stop()
