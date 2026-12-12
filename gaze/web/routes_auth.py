"""
口令登录 / 登出（TCP 面板模式）。

由 gaze.web.app 组合成 Handler；本模块不复制 app 级符号，
统一经 `_app` 动态查找（测试打桩因此仍然生效）。
"""
from __future__ import annotations

import hmac
import json
import time

from . import app as _app


class AuthRoutes:
    def _handle_session(self, path: str) -> None:
        """TCP 面板登录 / 登出。"""
        if path == "/api/logout":
            if _app._panel_auth_required():
                _app._bump_auth_epoch()
            self.send_response(200)
            self.send_header("Set-Cookie",
                             _app._session_cookie_header(""))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", "2")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(b"{}")
            self.close_connection = True
            return
        client = self._client_key()
        wait = _app._login_blocked(client)
        if wait:
            self.send_response(429)
            self.send_header("Retry-After", str(wait))
            payload = json.dumps({"ok": False, "error": f"尝试过于频繁，请 {wait} 秒后再试"},
                                 ensure_ascii=False).encode("utf-8")
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
            return
        body = self._read_json()
        password = str(body.get("password") or "")
        if not _app._panel_auth_required():
            self._json({"ok": True, "auth_required": False})
            return
        # PBKDF2 很贵：限并发，避免并发请求把 CPU 打满
        with _app.PBKDF2_SEMAPHORE:
            ok = _app._check_password(password)
        if not ok:
            _app._record_login_failure(client)
            self._error("口令不正确", 401)
            return
        _app._clear_login_failures(client)
        cookie = _app._session_cookie_header(_app._session_value())
        payload = json.dumps({"ok": True}, ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)
        self.close_connection = True
