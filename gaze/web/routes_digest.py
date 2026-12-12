"""
面板主体路由：日报、趋势、画像、任务与日志。

由 gaze.web.app 组合成 Handler；本模块不复制 app 级符号，
统一经 `_app` 动态查找（测试打桩因此仍然生效）。
"""
from __future__ import annotations

import asyncio
import json
import mimetypes
import os
import threading
import traceback
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from . import app as _app


class DigestRoutes:
    @_app._guard_panel_storage
    def do_GET(self) -> None:  # noqa: N802
        parsed = _app.urllib.parse.urlparse(self.path)
        path = self._route_path()
        if parsed.path == "/healthz" or path == "/healthz":
            self._json({"ok": True})
            return
        if self.gateway_mode:
            if not path:
                self._error("未找到", 404)
                return
            if not self._require_gateway_access():
                return
            if parsed.path == _app.GATEWAY_PREFIX or path in ("/login", "/login.html"):
                self._redirect(_app.GATEWAY_PREFIX + "/")
                return
        else:
            if path in ("/login", "/login.html"):
                self._send(200, (_app.PACKAGE_DIR / "login.html").read_bytes(),
                           "text/html; charset=utf-8")
                return
            # 品牌资源与界面样式/脚本在登录前就要能取到（登录页的 logo、面板首屏）
            if self._serve_public_asset(path):
                return
            if not _app._panel_authorized(self.headers):
                if path in ("/", "/index.html"):
                    self._redirect("/login")
                    return
                self._error("未登录", 401)
                return
        query = _app.urllib.parse.parse_qs(parsed.query)
        try:
            if path in ("/", "/index.html"):
                html = (_app.PACKAGE_DIR / "ui.html").read_bytes()
                self._send(200, html, "text/html; charset=utf-8")
                return
            if path == "/api/backup/status":
                backup = _app._backup_module()
                admin = self._backup_admin()
                allowed = self.gateway_mode or _app._panel_auth_required()
                try:
                    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401

                    crypto = True
                except Exception:
                    crypto = False
                self._json({
                    "ok": True,
                    "allowed": allowed,
                    "reason": "" if allowed else "请先在安全设置中启用面板口令。",
                    "admin": admin,
                    "can_settings": admin,
                    "encryption_available": crypto,
                    "scopes": (["data", "settings", "all"] if admin else ["data"]) if allowed else [],
                    "max_archive_bytes": backup.MAX_ARCHIVE_BYTES,
                    "rationale": "" if admin else "设置与凭据仅限管理员备份",
                })
                return
            if path == "/api/state":
                cfg, store = _app._store_and_config()
                try:
                    self._json({
                        "ok": True,
                        "config": _app._config_payload(cfg),
                        "dates": _app._dates_payload(cfg, store),
                        "today": datetime.now(_app.ZoneInfo(cfg.timezone)).strftime("%Y-%m-%d"),
                        "yesterday": (datetime.now(_app.ZoneInfo(cfg.timezone)) - _app.timedelta(days=1)).strftime("%Y-%m-%d"),
                        "job": _app.STATE.snapshot(),
                        "app": {
                            "name": "观己 · gaze",
                            "version": _app.__version__,
                            "github": "https://github.com/sheetung/gaze",
                            "license": "MIT",
                        },
                    })
                finally:
                    store.close()
                return
            if path == "/api/digest":
                date = (query.get("date") or [""])[0]
                if not date:
                    self._error("缺少 date 参数")
                    return
                cfg, store = _app._store_and_config()
                try:
                    self._json({"ok": True, **_app._digest_payload(cfg, store, date)})
                finally:
                    store.close()
                return
            if path == "/api/stats":
                date_from = (query.get("from") or [""])[0]
                date_to = (query.get("to") or [""])[0]
                cfg, store = _app._store_and_config()
                try:
                    if not date_from or not date_to:
                        known = store.dates_with_events(1)
                        tz = _app.ZoneInfo(cfg.timezone)
                        date_to = date_to or (known[0] if known else datetime.now(tz).strftime("%Y-%m-%d"))
                        date_from = date_from or (
                            datetime.strptime(date_to, "%Y-%m-%d") - _app.timedelta(days=6)
                        ).strftime("%Y-%m-%d")
                    if date_from > date_to:
                        date_from, date_to = date_to, date_from
                    self._json({"ok": True, **store.stats_between(date_from, date_to)})
                finally:
                    store.close()
                return
            if path == "/api/profile":
                days_raw = (query.get("days") or ["30"])[0]
                date_to = (query.get("to") or [""])[0] or None
                try:
                    days = int(days_raw)
                except ValueError:
                    days = 30
                cfg, store = _app._store_and_config()
                try:
                    self._json({"ok": True, **_app._profile_payload(cfg, store, days=days,
                                                               date_to=date_to)})
                finally:
                    store.close()
                return
            if path == "/api/vocab":
                self._json({"ok": True, "vocab": _app.all_vocab()})
                return
            if path == "/api/transcript":
                bvid = (query.get("bvid") or [""])[0]
                if not bvid:
                    self._error("缺少 bvid 参数")
                    return
                cfg, store = _app._store_and_config()
                try:
                    self._json({"ok": True, **_app._transcript_payload(store, bvid)})
                finally:
                    store.close()
                return
            if path == "/api/job":
                self._json({"ok": True, **_app.STATE.snapshot()})
                return
            if path == "/api/report":
                date = (query.get("date") or [""])[0]
                cfg = _app._load_cfg()
                try:
                    if datetime.strptime(date, "%Y-%m-%d").date().isoformat() != date:
                        raise ValueError
                except ValueError:
                    self._error("date 必须是 YYYY-MM-DD 日期")
                    return
                target = (cfg.export_dir / f"{cfg.render.filename.format(date=date)}.html").resolve()
                if not target.is_relative_to(cfg.export_dir.resolve()):
                    self._error("日报路径超出导出目录", 400)
                    return
                if target.is_file():
                    report = target.read_bytes()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(report)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Security-Policy", "sandbox allow-scripts allow-popups allow-popups-to-escape-sandbox; default-src 'none'; "
                                     "script-src 'unsafe-inline'; style-src 'unsafe-inline'; img-src data: https: http:")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Connection", "close")
                    self.close_connection = True
                    self.end_headers()
                    self.wfile.write(report)
                else:
                    self._error("该日期还没有生成 HTML 日报", 404)
                return
            # 静态资源（界面样式/脚本/品牌图）
            if self._serve_public_asset(path):
                return
            if path == "/thumb":
                url = (query.get("u") or [""])[0]
                if not url:
                    self._error("缺少 u 参数", 400)
                    return
                if not _app._thumb_url_allowed(url):
                    self._error("不支持的图片地址", 400)
                    return
                cfg = _app._load_cfg()
                cached = _app._thumb_cache_path(cfg.cache_dir, url)
                if not cached.exists():
                    data = _app._fetch_thumb(url)
                    if data is None:
                        self._error("图片拉取失败", 502)
                        return
                    try:
                        cached.parent.mkdir(parents=True, exist_ok=True)
                        cached.write_bytes(data)
                    except OSError:
                        pass
                else:
                    data = cached.read_bytes()
                mime = _app.mimetypes.guess_type(cached.name)[0] or "image/jpeg"
                self._send_asset(200, data, mime, cache_seconds=86400)
                return
            if path.startswith("/cover/"):
                cfg = _app._load_cfg()
                name = _app.Path(_app.urllib.parse.unquote(path[len("/cover/"):])).name
                candidate = cfg.cache_dir / "covers" / name
                if candidate.exists():
                    mime = _app.mimetypes.guess_type(candidate.name)[0]
                    if mime not in {"image/jpeg", "image/png", "image/webp", "image/gif", "image/avif"}:
                        self._error("不支持的封面格式", 404)
                        return
                    self._send(200, candidate.read_bytes(), mime)
                    return
            self._error("未找到", 404)
        except _app.ConfigError as exc:
            self._error(str(exc), 400)
        except Exception as exc:  # pragma: no cover - 兜底
            # 把真实原因打到 stderr，方便在容器日志/终端里定位
            print("[ERROR] " + traceback.format_exc(limit=6), flush=True)
            self._error(f"服务端错误：{exc}", 500)

    @_app._guard_panel_storage
    def do_POST(self) -> None:  # noqa: N802
        route = self._route_path()
        if self.gateway_mode and not route:
            self._error("未找到", 404)
            return
        path = route
        if self.gateway_mode:
            if not self._require_gateway_access():
                return
            if path in ("/api/login", "/api/logout"):
                self._error("登录与退出由 fnOS 管理", 405)
                return
        elif path in ("/api/login", "/api/logout"):
            content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            if content_type != "application/json":
                # 跨站表单发不出 application/json，这一条就足以挡掉 CSRF；
                # 同时不清除 Origin 校验，避免再次误伤飞牛 App 的内嵌 WebView。
                self._error("仅接受 application/json 请求", 415)
                return
            try:
                self._handle_session(path)
            except _app.PayloadTooLarge:
                self._error("请求体过大", 413)
            except _app.ConfigError as exc:
                self._error(str(exc), 400)
            return
        elif not _app._panel_authorized(self.headers):
            self._error("未登录", 401)
            return
        content_type = self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
        if path.startswith("/api/backup/") and not (self.gateway_mode or _app._panel_auth_required()):
            self._error("请先在安全设置中启用面板口令", 403)
            return
        if path == "/api/backup/preview":
            if content_type != "application/octet-stream":
                self._error("请选择备份文件", 415)
                return
            if not _app._PREVIEW_LOCK.acquire(blocking=False):
                self._error("另一个备份正在校验", 409)
                return
            try:
                self._handle_backup_preview()
            finally:
                _app._PREVIEW_LOCK.release()
            return
        if content_type != "application/json":
            self._error("仅接受 application/json 请求", 415)
            return
        try:
            body = self._read_json()
            if path == "/api/backup/create":
                self._handle_backup_create(body)
                return
            if path == "/api/backup/restore":
                self._handle_backup_restore(body)
                return
            if path == "/api/config":
                before = _app._load_cfg()
                before_bind = (before.allow_lan, before.web_port)
                _app._apply_settings(body, before)
                cfg, store = _app._store_and_config()
                try:
                    after_bind = (cfg.allow_lan, cfg.web_port)
                    restarting = (after_bind != before_bind and _SUPERVISED_app._SUPERVISED                                  and not _app._GATEWAY_MODE)
                    host = "0.0.0.0" if cfg.allow_lan else "127.0.0.1"
                    payload = {
                        "ok": True,
                        "config": _app._config_payload(cfg),
                        "restarting": restarting,
                        "restart_url": (_app.GATEWAY_PREFIX + "/" if _app._GATEWAY_MODE                                        else f"http://127.0.0.1:{cfg.web_port}"),
                    }
                    if restarting:
                        payload["restart_host"] = host
                        payload["restart_port"] = cfg.web_port
                        _app.request_restart()
                    self._json(payload)
                finally:
                    store.close()
                return
            if path == "/api/llm/models":
                # 注意：body 已在 do_POST 开头读过，这里直接复用；
                # 再调一次 _read_json() 会因无字节可读而永久阻塞。

                cfg = _app._load_cfg()
                try:
                    base, key = _app._pick_scan_credentials(
                        requested_base=str(body.get("base_url") or ""), submitted_key=str(body.get("api_key") or ""),
                        saved_base=cfg.llm.base_url, saved_key=cfg.llm.api_key,
                    )
                except ValueError as exc:
                    self._error(str(exc))
                    return
                if _app.urllib.parse.urlsplit(base).scheme not in ("http", "https"):
                    self._error("Base URL 必须是 HTTP(S) 地址")
                    return
                url = base + "/models"
                request = _app.urllib.request.Request(
                    url, headers={"Authorization": f"Bearer {key}"}
                )
                # 本地/回环地址必须绕开系统代理，否则会把 127.0.0.1 交给代理去解析
                host = (_app.urllib.parse.urlparse(url).hostname or "").lower()
                try:
                    handlers = [_app._NoRedirect()]
                    if host in ("127.0.0.1", "localhost", "::1"):
                        handlers.append(_app.urllib.request.ProxyHandler({}))
                    with _app.urllib.request.build_opener(*handlers).open(request, timeout=15) as resp:
                        raw_bytes = resp.read()
                except _app.urllib.error.HTTPError as exc:
                    exc.close()
                    if exc.code == 401:
                        self._error("鉴权失败（HTTP 401）：请检查 API Key")
                    elif 300 <= exc.code < 400:
                        self._error("已阻止重定向，请填写最终 Base URL")
                    else:
                        self._error(f"上游返回 HTTP {exc.code}")
                    return
                except Exception as exc:
                    self._error(f"连接失败：{type(exc).__name__}")
                    return

                try:
                    payload = json.loads(raw_bytes.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    self._error("返回不是 JSON，可能不是 OpenAI 兼容端点")
                    return

                models = _app._extract_models(payload)
                if not models:
                    self._error("端点没有返回任何模型")
                    return

                vision_hints = [m for m in models if any(
                    k in m.lower() for k in ("vl", "vision", "4o", "omni", "gemini", "glm-4v")
                )]
                self._json({"ok": True, "models": models, "count": len(models),
                            "vision_candidates": vision_hints})
                return
            if path == "/api/webhook/test":
                from ..notify.feishu import normalize_url
                from ..notify.webhook import build_message, detect_format, send

                saved = _app._load_cfg().webhook
                url = normalize_url(_app._submitted_credential(body.get("url"))) or saved.url
                hook = _app.WebhookSettings(
                    enabled=True, url=url,
                    format=detect_format(url) or str(body.get("format") or saved.format).lower(),
                    secret=_app._resolve_webhook_test_secret(submitted=body.get("secret"), test_url=url, saved=saved),
                    mode="summary", timeout=saved.timeout,
                )
                if not hook.url:
                    self._error("请先填写 Webhook 地址")
                    return
                title, text = build_message(
                    date="示例日期", stats={"video_count": 0, "total_minutes": 0},
                    analysis={"insights": [{"type": "测试", "text": "这是一条来自 gaze 的测试消息，收到即说明配置正确。"}]},
                )
                try:
                    result = asyncio.run(send(hook, title=title, text=text))
                    # 上游文本与异常信息可能带完整凭据地址，只返回状态，不回显内容
                    ok = result.ok and 200 <= result.status < 300
                    payload_out = {"ok": ok, "status": result.status, "format": hook.format,
                                   "detail": "ok" if ok else "推送失败，请检查地址、加签和接收端状态"}
                except Exception:
                    payload_out = {"ok": False, "status": 0, "detail": "无法发送，请检查 Webhook 配置",
                                   "format": hook.format}
                self._json({"ok": True, "result": payload_out})
                return
            if path == "/api/run":
                try:
                    dates, skipped, defaulted = _app._prepare_run_dates(body, _app._load_cfg())
                except ValueError as exc:
                    self._error(str(exc))
                    return
                args = (dates, bool(body.get("ingest", True)), bool(body.get("summarize", True)),
                        bool(body.get("force", False)), bool(body.get("notify", len(dates) <= 1)))
                with _app.STATE.lock:
                    busy = _app.STATE.running
                    if not busy:
                        _app.STATE.running = True
                        _app.STATE.logs = []
                        _app.STATE.last_result = None
                        _app.STATE.progress = {"total": len(dates), "completed": 0, "current_date": None}
                if busy:
                    self._error("已有任务在运行", 409)
                    return
                try:
                    _app.threading.Thread(target=_app._run_job, args=args, daemon=True).start()
                except Exception:
                    with _app.STATE.lock:
                        _app.STATE.running = False
                        _app.STATE.last_result = {"ok": False, "error": "任务线程未启动", "dates": dates, "outcomes": []}
                    self._error("任务线程未启动，请稍后重试", 500)
                    return
                self._json({"ok": True, "started": True, "dates": dates,
                            "skipped_future": skipped, "default_date": defaulted})
                return
            self._error("未找到", 404)
        except _app.PayloadTooLarge:
            self._error("请求体过大", 413)
        except _app.ConfigError as exc:
            self._error(str(exc), 400)
        except Exception as exc:  # pragma: no cover
            print("[ERROR] " + traceback.format_exc(limit=6), flush=True)
            self._error(f"服务端错误：{exc}", 500)
