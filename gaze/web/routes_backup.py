"""Streaming backup transfer and storage operations under the panel maintenance guard."""
from __future__ import annotations

import os
import shutil
from datetime import datetime

from . import app as _app
from . import storage_jobs as jobs
from .. import backup
from ..storage import inventory
from ..storage.restore_guard import storage_session


class BackupRoutes:
    def _backup_actor(self) -> str:
        if self.gateway_mode:
            return 'gateway:' + _app._header_values(self.headers, 'X-Trim-Userid')[0] + ':' + str(self._backup_admin())
        return 'panel'

    def _backup_admin(self) -> bool:
        return (not self.gateway_mode) or _app._gateway_is_admin(self.headers)

    def _storage_get(self, path, query):
        allowed = self.gateway_mode or _app._panel_auth_required()
        admin = self._backup_admin()
        if path in ('/api/backup/progress', '/api/backup/download'):
            if not allowed:
                return self._error('请先启用面板口令', 403)
            actor = self._backup_actor()
            if path.endswith('/progress'):
                return self._json(dict(ok=True, **jobs.progress(actor, query.get('id', [''])[0])))
            try:
                with jobs.consume(actor, 'download', query.get('token', [''])[0]) as item:
                    self._stream_download(*item)
            except backup.BackupError as exc:
                self._error(str(exc), 400)
            except OSError:
                self.close_connection = True
            return
        cfg = _app._load_cfg()
        if path == '/api/storage':
            self._json({'ok': True, 'can_clear': allowed and admin,
                        'retention_days': cfg.render.retention_days,
                        'inventory': inventory.classify(cfg, _app._config_path()) if allowed and admin else None,
                        'sizes': backup.storage_sizes(cfg, details=True)})
            return
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401
            crypto = True
        except Exception:
            crypto = False
        free = None
        if allowed:
            try:
                free = shutil.disk_usage(cfg.data_dir).free
            except OSError:
                pass
        self._json(dict(ok=True, allowed=allowed, admin=admin, can_settings=admin, streaming=True,
                        free_bytes=free, reason='' if allowed else '请先在安全设置中启用面板口令。',
                        encryption_available=crypto, scopes=backup.available_scopes(admin) if allowed else [],
                        sizes=backup.storage_sizes(cfg) if allowed else None,
                        # These two values describe the legacy /create endpoint only.
                        max_expanded_bytes=backup.MAX_EXPANDED_BYTES, max_archive_bytes=backup.MAX_ARCHIVE_BYTES,
                        rationale='' if admin else '设置与凭据仅限管理员备份'))

    def _storage_post(self, path, body=None):
        if not (self.gateway_mode or _app._panel_auth_required()):
            return self._error('请先在安全设置中启用面板口令', 403)
        if path.startswith('/api/storage/') and not self._backup_admin():
            return self._error('仅管理员可以清理存储', 403)
        if _app.STATE.running:
            return self._error('任务运行中，请完成后再操作', 409)
        cfg = _app._load_cfg()
        from ..asr.preferences import is_preparing
        if is_preparing(cfg.data_dir / '.asr'):
            return self._error('语音组件正在准备，请完成后再操作', 409)
        actor = self._backup_actor()
        try:
            with storage_session(cfg.data_dir), jobs.operation(actor, self.headers.get('X-Gaze-Operation')) as update:
                if path.startswith('/api/storage/'):
                    return self._storage_clean(path, cfg, actor, body)
                if path == '/api/backup/preview':
                    return self._backup_preview(cfg, actor, update)
                if path == '/api/backup/restore':
                    return self._backup_restore(cfg, actor, body, update)
                return self._backup_create(cfg, actor, body, update, direct=path.endswith('/create'))
        except backup.BackupError as exc:
            self._error(str(exc), 400)
        except (OSError, _app.sqlite3.Error):
            self._error('传输中断或磁盘不可用，请检查存储空间和读写权限', 503)
        except Exception:
            self._error('存储操作失败，请检查文件和可用空间', 500)

    def _storage_clean(self, path, cfg, actor, body):
        config = _app._config_path()
        if path == '/api/storage/execute':
            with jobs.consume(actor, 'clean', body.get('token')) as plan:
                try:
                    result = inventory.execute(cfg, plan, config)
                except ValueError:
                    return self._error('清单已失效，请重新预览', 409)
            return self._json(dict(ok=True, **result))
        kinds = body.get('kinds')
        legacy = path == '/api/storage/clear'
        if legacy:
            if not isinstance(kinds, list) or not kinds or any(k not in ('covers', 'frames', 'snapshots') for k in kinds):
                return self._error('请选择有效的缓存类型')
            return self._error('请刷新面板，并先预览要清理的文件', 409)
        try:
            plan = inventory.plan(cfg, kinds, config)
        except ValueError:
            return self._error('请选择可安全清理的分类')
        token = jobs.issue(actor, 'clean', plan)
        self._json(dict(ok=True, token=token, summary=plan.summary))

    def _backup_create(self, cfg, actor, body, update, *, direct):
        from .. import backup_stream
        admin = self._backup_admin()
        scope = str(body.get('scope') or 'data').strip().lower()
        credentials = body.get('credentials', False)
        password = body.get('password')
        if scope not in backup.available_scopes(admin) or (credentials and not admin):
            return self._error('备份设置与凭据需要管理员权限', 403)
        parts = backup.SCOPES[scope]
        for part in ('cache', 'exports'):
            if part in parts and _app._config_path().is_relative_to((cfg.data_dir / part).resolve()):
                raise backup.BackupError('配置位于备份目录中，请使用数据库和设置备份')
        raw = backup.portable_settings(_app._read_raw_config()) if 'settings' in parts else {}
        stamp = datetime.now(_app.ZoneInfo(cfg.timezone)).strftime('%Y%m%d-%H%M%S')
        extension = 'gazebak' if password else 'zip'
        content_type = 'application/octet-stream' if password else 'application/zip'
        filename = f'gaze-backup-{scope}-{stamp}.{extension}'
        # Cached pre-0.13 pages buffer the response in a Blob. Apply their
        # advertised limits only on this compatibility path, never on /prepare.
        if direct:
            sizes = backup.storage_sizes(cfg)
            if sum(sizes.get(p) or 0 for p in parts) >= backup.MAX_EXPANDED_BYTES:
                raise backup.BackupError('旧版面板不支持大文件，请刷新后创建备份')
        space = jobs.Workspace(cfg.data_dir)
        try:
            path = space.path / 'download'
            backup_stream.create_file(cfg, raw, path, scope, credentials, password, progress=update)
            info = jobs.fingerprint(path)
            if direct:
                if info[2] > backup.MAX_ARCHIVE_BYTES:
                    raise backup.BackupError('旧版面板不支持大文件，请刷新后创建备份')
                return self._stream_download(path, info, filename, content_type)
            token = jobs.issue(actor, 'download', (path, info, filename, content_type), space)
            space = None
            self._json(dict(ok=True, token=token, size=info[2], filename=filename))
        finally:
            if space:
                space.close()

    def _stream_download(self, path, info, filename, content_type):
        if jobs.fingerprint(path) != info:
            raise backup.BackupError('备份已更改，请重新创建')
        with path.open('rb') as stream:
            opened = os.fstat(stream.fileno())
            if (opened.st_dev, opened.st_ino, opened.st_size, opened.st_mtime_ns) != info:
                raise backup.BackupError('备份已更改，请重新创建')
            self.send_response(200)
            self.send_header('Content-Type', content_type)
            self.send_header('Content-Length', str(info[2]))
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('Referrer-Policy', 'no-referrer')
            self.send_header('X-Content-Type-Options', 'nosniff')
            self.send_header('Connection', 'close')
            self.close_connection = True
            self.end_headers()
            shutil.copyfileobj(stream, self.wfile, jobs.CHUNK)

    def _backup_preview(self, cfg, actor, update):
        from .. import backup_stream
        lengths = _app._header_values(self.headers, 'Content-Length')
        if (self.headers.get('Transfer-Encoding') or len(lengths) != 1 or len(lengths[0]) > 19
                or not lengths[0].isascii() or not lengths[0].isdigit()):
            raise backup.BackupError('需要明确的备份文件大小')
        password = _app.urllib.parse.unquote(self.headers.get('X-Gaze-Backup-Password') or '')
        space = jobs.Workspace(cfg.data_dir)
        try:
            path, expanded = space.path/'upload', space.path/'expanded'
            jobs.receive(self.rfile, int(lengths[0]), path, update)
            expanded.mkdir(mode=0o700)
            manifest, checked = backup_stream.inspect_file(path, expanded, password, progress=update)
            path.unlink()
            # Don't send potentially tens of thousands of user filenames to the browser.
            manifest['entry_count'] = len(manifest.pop('entries', ()))
            restorable = [p for p in checked.parts if p != 'settings' or self._backup_admin()]
            if not restorable:
                return self._error('这份备份包含设置，需要管理员权限才能恢复', 403)
            token = jobs.issue(actor, 'restore', checked, space)
            space = None
            self._json(dict(ok=True, token=token, manifest=manifest, restorable_parts=restorable))
        finally:
            if space:
                space.close()

    def _backup_restore(self, cfg, actor, body, update):
        wanted = body.get('parts')
        if (not isinstance(wanted, list) or not wanted or len(wanted) > 5
                or any(part not in (*backup.PARTS, 'data') for part in wanted)):
            return self._error('请选择有效的恢复范围')
        if 'settings' in wanted and not self._backup_admin():
            return self._error('恢复设置需要管理员权限', 403)
        with jobs.consume(actor, 'restore', body.get('token')) as checked:
            current = _app._read_raw_config() if 'settings' in wanted else {}
            try:
                result = backup.restore(checked, cfg, current, _app._config_path(), wanted,
                                        progress=update, protect_account=True)
            finally:
                if os.path.lexists(cfg.data_dir / '.gaze-restore.pending'):
                    _app._RECOVERY_REQUIRED = True
        with _app.STATE.lock:
            _app.STATE.logs = []
            _app.STATE.last_result = None
        if result.need_reload_config:
            _app.SCHEDULER.reload()
        self._json(dict(ok=True, restored=list(result.restored), skipped=list(result.skipped)))
