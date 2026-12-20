"""Offline regression tests for job state and credential-safe web settings."""
import base64
import io
import json
import urllib.error
from datetime import datetime
from email.message import Message
from types import SimpleNamespace

import pytest

from gaze import service
from gaze.config import load_config
from gaze.notify import webhook
from gaze.web import app


PANEL_TOKEN_ENV = "GAZE_" + "PANEL_TOKEN"


class Post(app.Handler):
    def __init__(self, path, body):
        self.path = path
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.headers = {"Content-Length": len(raw), "Content-Type": "application/json"}
        self.rfile = io.BytesIO(raw)

    def _json(self, data, code=200):
        self.response = code, data


def post(path, body):
    handler = Post(path, body)
    handler.do_POST()
    return handler.response


@pytest.fixture
def cfg(monkeypatch, tmp_path):
    from gaze.config import _ENV_OVERRIDES

    for name in (*_ENV_OVERRIDES, PANEL_TOKEN_ENV, "GAZE_REQUIRE_PANEL_AUTH"):
        monkeypatch.delenv(name, raising=False)
    path = tmp_path / "config.toml"
    path.write_text(
        '[general]\ntimezone = "UTC"\n'
        '[llm]\nbase_url = "https://saved.example/v1"\napi_key = "synthetic-model-key"\n'
        '[webhook]\nenabled = true\nurl = "https://receiver.example/hook/synthetic-token"\n'
        'secret = "synthetic-signing-secret"\n', encoding="utf-8",
    )
    monkeypatch.setenv("GAZE_CONFIG_PATH", str(path))
    monkeypatch.setattr(app, "STATE", app.AppState())
    monkeypatch.setattr(app, "_local_ipv4", lambda: [])
    return path


@pytest.mark.parametrize("body", [b"{", [], {"date": "2020-02-30"},
                                  {"from": "2020-01-01"}, {"date": "2999-01-01"}])
def test_invalid_run_preserves_existing_state(cfg, monkeypatch, body):
    monkeypatch.setattr(app.threading, "Thread", lambda **kw: pytest.fail("invalid job started"))
    app.STATE.logs = ["previous run"]
    assert post("/api/run", body)[0] == 400
    assert not app.STATE.running
    assert app.STATE.logs == ["previous run"]
    app.STATE.running = True
    assert post("/api/run", body)[0] == 400
    assert app.STATE.running


def test_failed_thread_start_releases_job_for_retry(cfg, monkeypatch):
    class Broken:
        def start(self):
            raise RuntimeError("thread startup failed")

    args = []

    def start(**kw):
        args.append(kw["args"])
        return Broken() if len(args) == 1 else SimpleNamespace(start=lambda: None)

    monkeypatch.setattr(app.threading, "Thread", start)
    assert post("/api/run", {"date": "2020-01-01"})[0] == 500
    assert not app.STATE.running
    assert app.STATE.last_result["ok"] is False
    assert post("/api/run", {"date": "2020-01-01"})[0] == 200
    assert app.STATE.running
    assert post("/api/run", {"date": "2020-01-01"})[0] == 409
    assert len(args) == 2


def test_default_date_and_future_filter(cfg, monkeypatch):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2024, 5, 2, 12, tzinfo=tz)

    monkeypatch.setattr(app, "datetime", FixedDateTime)
    monkeypatch.setattr(app.threading, "Thread", lambda **kw: SimpleNamespace(start=lambda: None))
    status, payload = post("/api/run", {})
    assert status == 200 and payload["default_date"]
    assert payload["dates"] == ["2024-05-01"]
    app.STATE.running = False
    status, payload = post("/api/run", {"from": "2024-05-01", "to": "2024-05-04"})
    assert status == 200 and not payload["default_date"]
    assert payload["dates"] == ["2024-05-01", "2024-05-02"]
    assert payload["skipped_future"] == ["2024-05-03"]


def test_date_outcomes_keep_failures_and_continue(cfg, monkeypatch):
    dates = ["2024-05-01", "2024-05-02", "2024-05-03"]
    closed = []
    seen_progress = []

    class FakeService:
        def __init__(self, config, progress):
            self.store = SimpleNamespace(close=lambda: closed.append(True),
                                         get_daily_digest=lambda date: {"status": "done"})

        async def process_day(self, date, *, force):
            seen_progress.append(app.STATE.snapshot()["progress"])
            if date == dates[1]:
                raise RuntimeError("report dependency unavailable")
            failed = [{"bvid": "BVfake", "title": "fixture", "reason": "test failure"}] if date == dates[0] else []
            return service.RunSummary(date, processed=1, failed=failed)

        async def build_report(self, date, *, force):
            assert force
            return {"files": {"html": f"{date}.html"}}

    monkeypatch.setattr(service, "DigestService", FakeService)
    app.STATE.running = True
    app._run_job(dates, False, True, False, False)
    state = app.STATE.snapshot()
    assert not state["running"]
    assert closed == [True]
    assert state["progress"] == {"total": 3, "completed": 3, "current_date": None}
    assert [progress["current_date"] for progress in seen_progress] == dates
    result = state["last_result"]
    assert not result["ok"]
    assert [outcome["ok"] for outcome in result["outcomes"]] == [False, False, True]
    assert result["outcomes"][0]["failed"][0]["bvid"] == "BVfake"
    assert result["outcomes"][1]["error"]
    assert result["date"] == dates[2] and result["files"] == {"html": f"{dates[2]}.html"}


def _failing_ingest(fail_date, code):
    """构造一个在指定日期抓取失败的 DigestService 替身。"""
    from gaze.fetch.bilibili import BilibiliError

    class FakeService:
        instances = []

        def __init__(self, cfg, progress):
            self.store = SimpleNamespace(close=lambda: None,
                                         get_daily_digest=lambda date: {"status": "done"})
            self.seen = []
            FakeService.instances.append(self)

        async def ingest(self, date):
            self.seen.append(date)
            if date == fail_date:
                raise BilibiliError(f"接口返回错误 code={code}", code=code)

        async def process_day(self, date, *, force):
            return service.RunSummary(date)

        async def build_report(self, date, *, force):
            return {"files": {}}
    return FakeService


def test_ingest_login_failure_stops_remaining_dates_with_clear_reason(cfg, monkeypatch):
    fake = _failing_ingest("2026-12-15", -101)
    monkeypatch.setattr(service, "DigestService", fake)
    app.STATE.running = True
    app._run_job(["2026-12-15", "2026-12-16", "2026-12-17"], True, True, False, False)
    state = app.STATE.snapshot()
    logs = "\n".join(state["logs"])
    assert fake.instances[0].seen == ["2026-12-15"], "登录失效后不应继续抓后面的日期"
    assert "B 站登录已失效" in logs
    assert "RuntimeError" not in logs and "未知异常" not in logs
    assert "请更新 Cookie（SESSDATA）后重新开始" in logs
    assert not state["running"] and state["last_result"]["ok"] is False


def test_ingest_failure_keeps_other_dates_without_masking(cfg, monkeypatch):
    fake = _failing_ingest("2026-12-16", -500)
    monkeypatch.setattr(service, "DigestService", fake)
    app.STATE.running = True
    app._run_job(["2026-12-15", "2026-12-16", "2026-12-17"], True, True, False, False)
    state = app.STATE.snapshot()
    assert fake.instances[0].seen == ["2026-12-15", "2026-12-16", "2026-12-17"]
    assert len(state["last_result"]["outcomes"]) == 3
    assert "未知异常" not in "\n".join(state["logs"])
    assert "code=-500" in "\n".join(state["logs"])


def test_webhook_credentials_not_echoed_and_blank_keeps_settings(cfg, monkeypatch):
    monkeypatch.setenv("GAZE_ALLOW_LAN", "false")
    monkeypatch.setenv("GAZE_PORT", "9123")
    initial = load_config(cfg)
    status, result = post("/api/config", {"webhook": {"url": "", "secret": ""}})
    assert status == 200
    saved = load_config(cfg)
    assert saved.webhook.url == initial.webhook.url and saved.webhook.secret == initial.webhook.secret
    hook = result["config"]["webhook"]
    assert hook["url_configured"] and "url" not in hook and "feishu_token" not in hook
    assert initial.webhook.url not in json.dumps(result)
    assert initial.webhook.secret not in json.dumps(result)
    web = result["config"]["web"]
    assert not web["allow_lan"] and web["port"] == 9123
    active = {row["key"]: row["env"] for row in web["env_overrides"] if row["active"]}
    assert active == {"allow_lan": "GAZE_ALLOW_LAN", "port": "GAZE_PORT"}


@pytest.mark.parametrize("url, supplied, wanted", [
    ("", "", "synthetic-signing-secret"),
    ("https://receiver.example/hook/other", "", ""),
    ("https://receiver.example/hook/other", "explicit-key", "explicit-key"),
])
def test_webhook_test_only_reuses_secret_for_same_destination(cfg, monkeypatch, url, supplied, wanted):
    captured = []

    async def fake_send(settings, **kw):
        captured.append((settings.url, settings.secret))
        return webhook.PushResult(False, 400, settings.url + settings.secret, settings.format, settings.url)

    monkeypatch.setattr(webhook, "send", fake_send)
    status, result = post("/api/webhook/test", {"url": url, "secret": supplied})
    effective_url = url or load_config(cfg).webhook.url
    assert status == 200 and not result["result"]["ok"]
    assert captured == [(effective_url, wanted)]
    assert effective_url not in json.dumps(result)
    assert not wanted or wanted not in json.dumps(result)


@pytest.mark.parametrize("use_env", [False, True])
def test_model_destination_change_does_not_reuse_configured_key(cfg, monkeypatch, use_env):
    if use_env:
        monkeypatch.setenv("GAZE_LLM_API_KEY", "synthetic-environment-key")
    monkeypatch.setattr(app.urllib.request, "build_opener", lambda *a: pytest.fail("network request"))
    changed = {"base_url": "https://other.example/v1", "api_key": ""}
    assert post("/api/llm/models", changed)[0] == 400
    assert post("/api/config", {"llm": changed})[0] == 400
    assert load_config(cfg).llm.base_url == "https://saved.example/v1"


def test_scan_blocks_redirect_and_suppresses_upstream_details(cfg, monkeypatch):
    calls = []

    def build_opener(*handlers):
        redirect, = [h for h in handlers if isinstance(h, app.urllib.request.HTTPRedirectHandler)]

        def open_request(request, *, timeout):
            calls.append(request.full_url)
            headers = Message()
            headers["Location"] = "https://redirect.example/models"
            assert redirect.redirect_request(request, None, 302, "Found", headers, headers["Location"]) is None
            raise urllib.error.HTTPError(request.full_url, 302, "Found", headers, io.BytesIO(b"private upstream body"))

        return SimpleNamespace(open=open_request)

    monkeypatch.setattr(app.urllib.request, "build_opener", build_opener)
    status, result = post("/api/llm/models", {"base_url": "https://saved.example/v1/"})
    assert calls == ["https://saved.example/v1/models"]
    assert status == 400 and "重定向" in result["error"]
    assert "private upstream body" not in json.dumps(result)


def test_panel_auth_protects_get_and_post_before_body(cfg, monkeypatch):
    value = "synthetic-panel-password"
    monkeypatch.setenv(PANEL_TOKEN_ENV, value)
    get = Post("/api/job", {})
    get.do_GET()
    assert get.response[0] == 401
    assert post("/api/run", b"{")[0] == 401
    health = Post("/healthz", {})
    health.do_GET()
    assert health.response == (200, {"ok": True})
    get.headers["Authorization"] = "Basic " + base64.b64encode(f"gaze:{value}".encode()).decode()
    get.do_GET()
    assert get.response[0] == 200
    for invalid in ("Basic ???", "Basic " + base64.b64encode(b"other:invalid").decode()):
        get.headers["Authorization"] = invalid
        get.do_GET()
        assert get.response[0] == 401


def test_post_rejects_non_json_before_reading_body(cfg):
    handler = Post("/api/run", {})
    handler.headers.update({"Content-Type": "text/plain"})
    handler.do_POST()
    assert handler.response[0] == 415
    assert handler.rfile.tell() == 0


@pytest.mark.parametrize("headers", [
    {"Origin": "https://different.example", "Host": "panel.example"},
    {"Sec-Fetch-Site": "cross-site"},
    {"Origin": "http://fnnas.local:8787"},
])
def test_post_accepts_foreign_origin_from_embedded_webviews(cfg, headers):
    """飞牛等 App 的内嵌 WebView 会带不同 Origin，不能再据此拒绝。"""
    handler = Post("/api/run", {})
    handler.headers.update(headers)
    handler.headers.setdefault("Content-Type", "application/json")
    handler.do_POST()
    assert handler.response[0] != 403


def test_required_panel_auth_fails_before_binding(cfg, monkeypatch):
    monkeypatch.setenv("GAZE_REQUIRE_PANEL_AUTH", "1")
    monkeypatch.setattr(app, "ThreadingHTTPServer", lambda *a: pytest.fail("server should not bind"))
    with pytest.raises(SystemExit, match="GAZE_REQUIRE_PANEL_AUTH"):
        app.serve()
