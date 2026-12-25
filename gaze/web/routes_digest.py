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


def _report_content(cfg, date, fmt, store):
    from .. import backup
    from ..service import stored_report
    candidate = cfg.export_dir / f"{cfg.render.filename.format(date=date)}.{fmt}"
    try:
        if candidate.parent == cfg.export_dir:
            backup._check_parents(candidate)
            info = backup._fs_entry(candidate)
            if info and info.st_nlink == 1:
                with candidate.open('rb') as source:
                    header = source.read(1024).replace(b'\r\n', b'\n')
                    title = f'B站观看日报 · {date}'
                    if (f'<title>{title}</title>'.encode() in header if fmt == 'html' else
                            header.startswith(f'# {title}\n\n> '.encode())):
                        source.seek(0)
                        return source.read()
    except (backup.BackupError, OSError):
        pass
    return stored_report(cfg, store(), date, fmt) if cfg.db_path.is_file() else None


_report_lock = _app.threading.Lock()


class DigestRoutes:
    def _prepare_report_zip(self, body):
        import shutil
        import zipfile
        from contextlib import ExitStack
        from .. import backup
        from . import storage_jobs as jobs

        cfg = _app._load_cfg()
        fmt = body.get('format')
        if fmt not in ('html', 'md') or set(body) != {'from','to','format'}:
            return self._error('请选择起止日期和导出格式')
        try:
            dates, skipped, _ = _app._prepare_run_dates(body, cfg)
            if skipped or max(body['from'], body['to']) > _app._now_local(cfg).date().isoformat():
                return self._error('不能选择未来日期')
            if abs((datetime.fromisoformat(body['to']) - datetime.fromisoformat(body['from'])).days) > 60:
                return self._error('一次最多导出 60 天')
        except (TypeError, ValueError):
            return self._error('请选择有效日期')
        if not _report_lock.acquire(blocking=False):
            return self._error('正在打包日报，请稍后再试',409)
        space = None
        try:
            space = jobs.Workspace(cfg.data_dir)
            path = space.path / 'reports.zip'
            missing = []
            with ExitStack() as resources, zipfile.ZipFile(path, 'x', zipfile.ZIP_DEFLATED) as archive:
                db = None
                def store():
                    nonlocal db
                    if db is None:
                        db = resources.enter_context(_app.Store(cfg.db_path))
                    return db
                for day in dates:
                    report = _report_content(cfg,day,fmt,store)
                    if report is None:
                        missing.append(day)
                        continue
                    if shutil.disk_usage(space.path).free < len(report) + 32*jobs.CHUNK:
                        return self._error('可用空间不足，请缩短导出区间',507)
                    archive.writestr(f'gaze-{day}.{fmt}',report)
                    del report
                if len(missing)==len(dates):
                    return self._error('所选日期没有可导出的日报',404)
                if missing:
                    archive.writestr('未导出日期.txt','\n'.join(missing))
            name=f'gaze-{dates[0]}_{dates[-1]}-{fmt}.zip'
            ticket=jobs.issue(self._backup_actor(),'reports',(path,jobs.fingerprint(path),name,'application/zip'),space)
            space=None
            self._json(dict(ok=True,token=ticket,count=len(dates)-len(missing),missing=missing))
        except (OSError,backup.BackupError,_app.sqlite3.Error):
            self._error('无法打包日报，请检查磁盘空间和权限',503)
        finally:
            _report_lock.release()
            if space:
                space.close()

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
                html = _app._render_ui_html()
                self._send(200, html, "text/html; charset=utf-8")
                return
            if path == '/api/account/status':
                return self._account_request('status', {})
            if path == '/api/asr/status':
                from ..asr import preferences
                admin = (self.gateway_mode or _app._panel_auth_required()) and self._backup_admin()
                self._json(preferences.status(_app._load_cfg().data_dir / '.asr', admin))
                return
            if path in ('/api/storage', '/api/backup/status', '/api/backup/download', '/api/backup/progress'):
                return self._storage_get(path, query)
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
                        "schedule": _app.SCHEDULER.status(),
                        "vision_env": _app._vision_environment(),
                        "app": {
                            "name": "观己 · gaze",
                            "version": _app.__version__,
                            "homepage": "https://sheetung.github.io/gaze/",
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
            if path == "/api/llm/usage":
                cfg, store = _app._store_and_config()
                try:
                    today_str = datetime.now(_app.ZoneInfo(cfg.timezone)).strftime("%Y-%m-%d")
                    self._json({"ok": True, **store.llm_usage_summary(today_str, days=14)})
                finally:
                    store.close()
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
                self._json({"ok": True, **_app.STATE.snapshot(),
                            "schedule": _app.SCHEDULER.status(),
                            "vision_env": _app._vision_environment()})
                return
            if path in ('/api/logs', '/api/logs/export'):
                run = query.get('run', ['latest'])[0]
                try:
                    cfg = _app._load_cfg()
                    with _app.STATE.lock:
                        history = _app.STATE.history(cfg)
                        if path.endswith('/export'):
                            data = {'text': history.export(run)}
                        else:
                            data = history.page(run, query.get('level', [''])[0], query.get('before', [''])[0])
                            data['warning'] = _app.STATE.log_warning or data['warning']
                    self._json({'ok': True, **data})
                except ValueError as exc:
                    self._error(str(exc), 400)
                except LookupError:
                    self._error('日志不存在或已过期', 404)
                except (OSError, _app.sqlite3.Error):
                    self._error('无法读取日志，请检查数据目录和磁盘空间', 503)
                return
            if path == '/api/report/download':
                from . import storage_jobs as jobs
                from .. import backup
                try:
                    with jobs.consume(self._backup_actor(),'reports',query.get('token',[''])[0]) as item:
                        self._stream_download(*item)
                except backup.BackupError:
                    self._error('下载已失效，请重新导出',400)
                except OSError:
                    self.close_connection = True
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
                download = 'download' in _app.urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                fmt = query.get('download', [''])[0] if download else 'html'
                if fmt not in ('html', 'md'):
                    return self._error('请选择 HTML 或 Markdown 格式', 400)
                candidate = cfg.export_dir / f"{cfg.render.filename.format(date=date)}.{fmt}"
                target = candidate.resolve()
                if not target.is_relative_to(cfg.export_dir.resolve()):
                    self._error("日报路径超出导出目录", 400)
                    return
                if download:
                    from contextlib import ExitStack
                    with ExitStack() as resources:
                        report = _report_content(cfg,date,fmt,lambda: resources.enter_context(_app.Store(cfg.db_path)))
                elif target.is_file():
                    report = target.read_bytes()
                elif 'html' in cfg.render.formats and cfg.db_path.is_file():
                    from ..service import stored_report_html
                    with _app.Store(cfg.db_path) as store:
                        report = stored_report_html(cfg, store, date)
                else:
                    report = None
                if report is not None:
                    self.send_response(200)
                    self.send_header('Content-Type', 'text/markdown; charset=utf-8' if fmt == 'md' else 'text/html; charset=utf-8')
                    if download:
                        self.send_header('Content-Disposition', f'attachment; filename="gaze-{date}.{fmt}"')
                        self.send_header('X-Content-Type-Options', 'nosniff')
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
                    self._error('该日期没有可导出的日报' if download else '该日期还没有生成 HTML 日报', 404)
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
                mime = _app._detect_image_mime(data, url)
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
            return self._storage_post(path)
        if content_type != "application/json":
            self._error("仅接受 application/json 请求", 415)
            return
        try:
            body = self._read_json()
            if path in ('/api/account/start', '/api/account/poll', '/api/account/confirm', '/api/account/cancel', '/api/account/logout'):
                return self._account_request(path.rsplit('/',1)[1], body)
            if path == '/api/report/prepare':
                return self._prepare_report_zip(body)
            if path in ('/api/asr/settings', '/api/asr/prepare'):
                from ..asr import preferences
                if not ((self.gateway_mode or _app._panel_auth_required()) and self._backup_admin()):
                    self._error('请使用管理员账号或启用面板口令后设置转写', 403)
                    return
                root = _app._load_cfg().data_dir / '.asr'
                try:
                    if path.endswith('/settings'):
                        preferences.save(root, body)
                    else:
                        if body:
                            raise ValueError('不支持自定义下载参数')
                        preferences.prepare(root)
                    self._json(preferences.status(root, True))
                except ValueError as exc:
                    self._error(str(exc), 400)
                except OSError:
                    self._error('无法保存转写设置，请检查数据目录权限', 503)
                return
            if path == '/api/storage/retention':
                from ..render.retention import prune_reports
                if not ((self.gateway_mode or _app._panel_auth_required()) and self._backup_admin()):
                    self._error('请使用管理员账号或启用面板口令后设置', 403)
                    return
                days = body.get('days')
                if type(days) is not int or not 0 <= days <= 36500:
                    self._error('保留天数须为 0 到 36500 的整数')
                    return
                with _app.STATE.lock:
                    if _app.STATE.running:
                        self._error('任务运行中，请稍后再设置', 409)
                        return
                    raw = _app._read_raw_config()
                    raw.setdefault('render', {})['retention_days'] = days
                    _app._write_config(raw)
                    result = prune_reports(_app._load_cfg())
                self._json({'ok': True, **result})
                return
            if path in ('/api/storage/plan', '/api/storage/execute', '/api/storage/clear'):
                return self._storage_post(path, body)
            if path == '/api/logs/clear':
                try:
                    cfg = _app._load_cfg()
                    with _app.STATE.lock:
                        busy = _app.STATE.running
                        if not busy:
                            _app.STATE.history(cfg).clear()
                            _app.STATE.logs.clear()
                            _app.STATE.last_result = None
                            _app.STATE.log_warning = ''
                            _app.STATE.log_revision += 1
                    if busy:
                        self._error('任务运行中，暂不能清空日志', 409)
                    else:
                        self._json({'ok': True})
                except (OSError, _app.sqlite3.Error):
                    self._error('无法清空日志，请检查数据目录和磁盘空间', 503)
                return
            if path in ('/api/backup/create', '/api/backup/prepare', '/api/backup/restore'):
                return self._storage_post(path, body)
            if self._handle_settings_post(path, body):
                return
            if path == "/api/run":
                try:
                    cfg = _app._load_cfg()
                    dates, skipped, defaulted = _app._prepare_run_dates(body, cfg)
                except ValueError as exc:
                    self._error(str(exc))
                    return
                args = (dates, bool(body.get("ingest", True)), bool(body.get("summarize", True)),
                        bool(body.get("force", False)), bool(body.get("notify", len(dates) <= 1)))
                if not _app.STATE.begin(cfg, dates, args[3]):
                    self._error("已有任务在运行", 409)
                    return
                try:
                    _app.threading.Thread(target=_app._run_job, args=args, daemon=True).start()
                except Exception:
                    with _app.STATE.lock:
                        _app.STATE.last_result = {"ok": False, "error": "任务线程未启动", "dates": dates, "outcomes": []}
                        _app.STATE.note('任务线程未启动', 'ERROR')
                        _app.STATE.finish('failed')
                    self._error("任务线程未启动，请稍后重试", 500)
                    return
                self._json({"ok": True, "started": True, "dates": dates,
                            "skipped_future": skipped, "default_date": defaulted})
                return
            if path == "/api/job/cancel":
                with _app.STATE.lock:
                    running = _app.STATE.running
                if not running:
                    self._json({"ok": True, "cancelling": False})
                    return
                _app.STATE.request_cancel()
                self._json({"ok": True, "cancelling": True})
                return
            self._error("未找到", 404)
        except _app.PayloadTooLarge:
            self._error("请求体过大", 413)
        except _app.ConfigError as exc:
            self._error(str(exc), 400)
        except Exception as exc:  # pragma: no cover
            print("[ERROR] " + traceback.format_exc(limit=6), flush=True)
            self._error(f"服务端错误：{exc}", 500)
