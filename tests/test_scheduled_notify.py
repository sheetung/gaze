"""定时任务失败提醒：只在配置允许时发送，并按日期去重。"""
import pytest

from gaze.config import load_config
from gaze.notify import webhook
from gaze.web import app


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    from gaze.config import _ENV_OVERRIDES

    for name in (*_ENV_OVERRIDES, "GAZE_REQUIRE_PANEL_AUTH"):
        monkeypatch.delenv(name, raising=False)
    data = tmp_path / "data"
    path = tmp_path / "config.toml"
    path.write_text(
        '[general]\ntimezone = "UTC"\ndata_dir = "%s"\n'
        '[llm]\napi_key = "synthetic-model-key"\n'
        '[bilibili]\nsessdata = "synthetic-sessdata"\n'
        '[webhook]\nenabled = true\nurl = "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=synthetic"\n'
        % data.as_posix(), encoding="utf-8")
    monkeypatch.setenv("GAZE_CONFIG_PATH", str(path))
    monkeypatch.setattr(app, "STATE", app.AppState())
    monkeypatch.setattr(app, "_local_ipv4", lambda: [])
    config = load_config(path)
    monkeypatch.setattr(app, "_load_cfg", lambda: config)
    data.mkdir(parents=True, exist_ok=True)
    return config


def _fake_run(config, failing=True, error="2026-12-15 处理失败：B 站登录已失效：请在设置里重新填写 Cookie（SESSDATA）后重试"):
    def run(dates, do_ingest, do_summarize, force, notify=True):
        app.STATE.begin(config, list(dates), False, 'scheduled')
        app.STATE.last_result = {'ok': not failing, 'error': error if failing else ''}
        app.STATE.finish('failed' if failing else 'success')
    return run


def test_failure_sends_one_alert_per_day(cfg, monkeypatch):
    calls = []

    async def fake_alert(settings, *, title, text):
        calls.append((title, text))
        return webhook.PushResult(True, 200, "ok", settings.format)

    monkeypatch.setattr(webhook, "push_alert", fake_alert)
    monkeypatch.setattr(app, "_run_job", _fake_run(cfg))

    first = app._scheduled_runner(cfg.schedule, "schedule")
    second = app._scheduled_runner(cfg.schedule, "schedule")

    assert first["status"] == "error" and second["status"] == "error"
    assert len(calls) == 1, "同一天同一目标只提醒一次"
    title, text = calls[0]
    assert "失败" in title and "Cookie" in text and "2026-12-15" in text


def test_no_alert_when_schedule_notify_disabled(cfg, monkeypatch):
    calls = []

    async def fake_alert(settings, *, title, text):
        calls.append(title)
        return webhook.PushResult(True, 200, "ok", settings.format)

    monkeypatch.setattr(webhook, "push_alert", fake_alert)
    monkeypatch.setattr(app, "_run_job", _fake_run(cfg))
    cfg.schedule.notify = False
    app._scheduled_runner(cfg.schedule, "schedule")
    assert calls == []


def test_no_alert_when_webhook_not_configured(cfg, monkeypatch):
    calls = []

    async def fake_alert(settings, *, title, text):
        calls.append(title)
        return webhook.PushResult(True, 200, "ok", settings.format)

    monkeypatch.setattr(webhook, "push_alert", fake_alert)
    monkeypatch.setattr(app, "_run_job", _fake_run(cfg))
    cfg.webhook.enabled = False
    app._scheduled_runner(cfg.schedule, "schedule")
    assert calls == []


def test_alert_failure_is_retried_next_cycle(cfg, monkeypatch):
    calls = []

    async def fail_alert(settings, *, title, text):
        calls.append(title)
        return webhook.PushResult(False, 500, "down", settings.format)

    monkeypatch.setattr(webhook, "push_alert", fail_alert)
    monkeypatch.setattr(app, "_run_job", _fake_run(cfg))
    app._scheduled_runner(cfg.schedule, "schedule")
    app._scheduled_runner(cfg.schedule, "schedule")
    assert len(calls) == 2, "提醒没发出去时，下一次补跑应再试"


def test_success_sends_no_failure_alert(cfg, monkeypatch):
    calls = []

    async def fake_alert(settings, *, title, text):
        calls.append(title)
        return webhook.PushResult(True, 200, "ok", settings.format)

    monkeypatch.setattr(webhook, "push_alert", fake_alert)
    monkeypatch.setattr(app, "_run_job", _fake_run(cfg, failing=False))
    result = app._scheduled_runner(cfg.schedule, "schedule")
    assert result["status"] == "ok" and calls == []
