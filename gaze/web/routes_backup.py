"""
备份的创建、预览与恢复（与任务互斥）。

由 gaze.web.app 组合成 Handler；本模块不复制 app 级符号，
统一经 `_app` 动态查找（测试打桩因此仍然生效）。
"""
from __future__ import annotations

import os
import shutil
import tempfile
from datetime import datetime
from pathlib import Path

from . import app as _app


class BackupRoutes:
    def _handle_backup_create(self, body: dict[str, _app.Any]) -> None:
        backup = _app._backup_module()
        admin = self._backup_admin()
        scope = str(body.get("scope") or "data").strip().lower()
        credentials = bool(body.get("credentials"))
        password = str(body.get("password") or "")
        if admin:
            allowed = ("data", "settings", "all")
        else:
            allowed = ("data",)
        if scope not in allowed:
            self._error("备份设置与凭据需要管理员权限", 403)
            return
        if credentials and not admin:
            self._error("备份凭据需要管理员权限", 403)
            return
        if _app.STATE.running:
            self._error("有任务正在运行，请等它结束后再备份", 409)
            return
        cfg = _app._load_cfg()
        raw = _app._read_raw_config() if scope != "data" else {}
        try:
            blob = backup.create(cfg, raw, scope, credentials, password)
        except backup.BackupError as exc:
            self._error(str(exc), 400)
            return
        stamp = datetime.now(_app.ZoneInfo(cfg.timezone)).strftime("%Y%m%d-%H%M%S")
        extension = "gazebak" if password else "zip"
        content_type = "application/octet-stream" if password else "application/zip"
        self._send_file(blob, f"gaze-backup-{scope}-{stamp}.{extension}", content_type)

    def _handle_backup_preview(self) -> None:
        backup = _app._backup_module()
        raw = self._read_raw_body(backup.MAX_ARCHIVE_BYTES)
        if raw is None:
            return
        password = _app.urllib.parse.unquote(self.headers.get("X-Gaze-Backup-Password") or "")
        try:
            manifest, checked = backup.inspect(raw, password)
        except backup.BackupError as exc:
            self._error(str(exc), 400)
            return
        admin = self._backup_admin()
        parts = manifest.get("parts") or []
        restorable = [p for p in parts if p != "settings" or admin]
        if not restorable:
            self._error("这份备份包含设置，需要管理员权限才能恢复", 403)
            return
        token = _app._issue_backup_ticket(checked, self._backup_actor())
        self._json({"ok": True, "token": token, "manifest": manifest,
                    "restorable_parts": restorable})

    def _handle_backup_restore(self, body: dict[str, _app.Any]) -> None:
        backup = _app._backup_module()
        admin = self._backup_admin()
        token = str(body.get("token") or "")
        wanted = body.get("parts")
        if (not isinstance(wanted, list) or not wanted
                or any(not isinstance(part, str) or part not in (*backup.PARTS, "data") for part in wanted)):
            self._error("请选择有效的恢复范围")
            return
        if "settings" in wanted and not admin:
            self._error("恢复设置需要管理员权限", 403)
            return
        if _app.STATE.running:
            self._error("有任务正在运行，请等它结束后再恢复", 409)
            return
        checked = _app._take_backup_ticket(token, self._backup_actor())
        if checked is None:
            self._error("预览已过期，请重新选择备份文件", 400)
            return
        cfg = _app._load_cfg()
        current = _app._read_raw_config() if "settings" in wanted else {}
        try:
            result = backup.restore(checked, cfg, current, _app._config_path(), wanted)
        except backup.BackupError as exc:
            self._error(str(exc), 400)
            return
        except OSError:
            self._error("无法写入备份，请检查可用空间和目录权限", 500)
            return
        with _app.STATE.lock:
            _app.STATE.logs = []
            _app.STATE.last_result = None
        self._json({"ok": True, "restored": list(result.restored), "skipped": list(result.skipped)})

    def _backup_actor(self) -> str:
        if self.gateway_mode:
            return "gateway:" + _app._header_values(self.headers, "X-Trim-Userid")[0]
        return "panel"

    def _backup_admin(self) -> bool:
        return (not self.gateway_mode) or _app._gateway_is_admin(self.headers)
