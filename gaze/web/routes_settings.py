"""设置读写、模型扫描与 Webhook 测试。

由 gaze.web.app 组合成 Handler；方法依赖基类提供的响应原语，
以及 app 模块里的配置读写函数。
"""
from __future__ import annotations

from . import app as _app
import json
import urllib.parse
import asyncio
from ..config import WebhookSettings
from ..notify.webhook import build_message
from ..notify.webhook import send


class SettingsRoutes:
    def _handle_settings_post(self, path, body):
        """返回 True 表示该路径已由设置域处理。"""
        if path == "/api/config":
            self._handle_config(body)
            return True
        if path == "/api/llm/models":
            self._handle_llm_models(body)
            return True
        if path == "/api/webhook/test":
            self._handle_webhook_test(body)
            return True
        return False

    def _handle_config(self, body):
        before = _app._load_cfg()
        before_bind = (before.allow_lan, before.web_port)
        speech = body.pop('speech', None)
        if speech is not None:
            from ..asr import preferences
            if not ((self.gateway_mode or _app._panel_auth_required()) and self._backup_admin()):
                self._error('仅管理员可修改转写设置', 403)
                return
            root = before.data_dir / '.asr'
            try:
                preferences.validate(root, speech)
            except ValueError as exc:
                self._error(str(exc), 400)
                return
        _app._apply_settings(body, before)
        if speech is not None:
            try:
                preferences.save(root, speech)
            except (ValueError, OSError):
                self._error('普通设置已保存，转写设置保存失败，请刷新后重试', 503)
                return
        cfg, store = _app._store_and_config()
        try:
            after_bind = (cfg.allow_lan, cfg.web_port)
            restarting = (after_bind != before_bind and _app._SUPERVISED
                          and not _app._GATEWAY_MODE)
            host = "0.0.0.0" if cfg.allow_lan else "127.0.0.1"
            # 配置已落盘：让定时任务立刻按新时间/开关重算，无需重启进程
            _app.SCHEDULER.reload()
            payload = {
                "ok": True,
                "config": _app._config_payload(cfg),
                "schedule": _app.SCHEDULER.status(),
                "restarting": restarting,
                "restart_url": (_app.GATEWAY_PREFIX + "/" if _app._GATEWAY_MODE
                                else f"http://127.0.0.1:{cfg.web_port}"),
            }
            if speech is not None:
                payload['speech'] = preferences.status(root, True)
            if restarting:
                payload["restart_host"] = host
                payload["restart_port"] = cfg.web_port
                _app.request_restart()
            self._json(payload)
        finally:
            store.close()
        return

    def _handle_llm_models(self, body):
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
                raw_bytes = resp.read(5 * 1024 * 1024)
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

    def _handle_webhook_test(self, body):
        from ..notify.feishu import normalize_url
        from ..notify.webhook import build_message, detect_format, send

        saved = _app._load_cfg().webhook
        url = normalize_url(_app._submitted_credential(body.get("url"))) or saved.url
        hook = WebhookSettings(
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
