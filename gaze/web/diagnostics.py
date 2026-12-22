"""面板任务日志。独立于日报数据库，备份不会收录。调用方持有 AppState.lock。"""
from __future__ import annotations

import json
import os
import platform
import re
import sqlite3
import time
from collections import Counter
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .. import __version__
from ..config import Config

MAX_BYTES = 10 * 1024 * 1024
KEEP_SECONDS = 7 * 86400
PAGE = 400
STATUS = {'running': '运行中', 'success': '已完成', 'partial': '部分失败', 'failed': '失败',
          'cancelled': '手动停止', 'interrupted': '服务中断', 'skipped': '已跳过'}
TRUNCATED = '已达到存储上限，仅保留本次任务较新的日志。'
# 只提取可用于定位故障的类别，不在诊断文本中复述外部错误。
CAUSE = re.compile(r'ReadTimeout|ConnectTimeout|ConnectError|WriteTimeout|PoolTimeout|RemoteProtocolError|SSLError|'
                   r'JSONDecodeError|JSON 重试失败|模型输出被截断|模型输出疑似截断|模型正文为空|JSON 格式错误|'
                   r'未返回有效 JSON 对象|JSON 缺少必要正文|模型响应无法解析为 JSON|总结降级保存|无可用字幕|熔断停止|'
                   r'预览图不可用|触发限流|风控停止|超出预算|取音失败|(?:在线|本地)转写(?:失败|超时|结果不可用)')


def clean(value: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            value = value.replace(secret, '[已隐藏]')
    value = re.sub(r'(?i)https?://\S+|(?:cookie|authorization|bearer|sessdata|bili_jct|buvid3|api[_-]?key|access_token|secret)\s*[:= ]\s*.+|sk-[\w-]{8,}', '[已隐藏]', value)
    return ' '.join(value.split())[:1024]


def _storage_info(path):
    """Diagnostic export must never create, migrate or print a database path."""
    if not path.is_file():
        return {}
    try:
        from contextlib import closing
        from ..storage.schema import SCHEMA_VERSION
        with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=.3)) as db:
            db.execute('PRAGMA trusted_schema=OFF')
            version = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            if not version or version[0] != str(SCHEMA_VERSION):
                return {}
            last = db.execute('SELECT version, duration_ms FROM schema_migrations ORDER BY version DESC LIMIT 1').fetchone()
            fields = {'数据库版本': SCHEMA_VERSION}
            if last and last[0] == SCHEMA_VERSION and type(last[1]) is int and 0 <= last[1] <= 86400000:
                fields['最近迁移'] = f'{SCHEMA_VERSION-1} → {SCHEMA_VERSION}，成功，{last[1]} ms'
            return fields
    except (OSError, sqlite3.Error):
        return {}


def context(cfg: Config, gateway: bool, force: bool) -> tuple[str, tuple[str, ...]]:
    secrets = (cfg.llm.api_key, cfg.bilibili.sessdata, cfg.bilibili.bili_jct, cfg.bilibili.buvid3,
               cfg.webhook.url, cfg.webhook.secret, cfg.asr.cloud_api_key)

    def model(name):
        if not name:
            return '未配置'
        if (not re.fullmatch(r'[\w.-]+(?:/[\w.-]+)*(?::[\w.-]+)?', name) or len(name) > 100
                or '..' in name or clean(name, secrets) != name or re.search(r'(?i)BV1\w{9}', name)):
            return '[已隐藏]'
        return name

    mode = 'fnOS' if gateway else ('Docker' if Path('/.dockerenv').exists() or 'GAZE_PUBLISH_HOST' in os.environ else '直接运行')
    fields = {'应用版本': __version__, '部署方式': mode, '系统架构': platform.machine(),
              'Python': platform.python_version(), 'B 站登录': '已配置' if cfg.bilibili.has_login else '未配置',
              'API Key': '已配置' if cfg.llm.has_key else '未配置', '单条模型': model(cfg.llm.item_model),
              '概览模型': model(cfg.llm.digest_model), '视觉模型': model(cfg.llm.vision_model),
              '视觉采样': '开' if cfg.vision.enabled else '关', '最大帧数': cfg.vision.max_frames,
              '采样策略': '智能' if cfg.vision.scene_detect else f'间隔至少 {cfg.vision.min_interval_sec} 秒',
              '采样精度': {'economy':'节省', 'balanced':'均衡', 'detailed':'详细', 'custom':'自定义'}.get(cfg.vision.sampling_profile, '均衡') if cfg.vision.scene_detect else '按间隔',
              '相似去重': '开' if cfg.vision.deduplicate else '关',
              '裁剪黑边': '开' if cfg.vision.crop_black_bars else '关',
              '每批帧数': cfg.vision.frames_per_request, '并发数': cfg.bilibili.max_concurrency,
              '忽略缓存': '是' if force else '否'}
    fields.update(_storage_info(cfg.db_path))
    return '\n'.join(f'{key}  {value}' for key, value in fields.items()), secrets


def parse_id(value: str) -> int:
    if not re.fullmatch(r'[1-9][0-9]{0,18}', value) or int(value) >= 2**63:
        raise ValueError('无效的日志编号')
    return int(value)


class Journal:
    def __init__(self, directory: Path):
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / 'diagnostics.sqlite3'
        with self.connection() as db:
            db.execute('PRAGMA auto_vacuum=FULL')
            db.executescript('''
                CREATE TABLE IF NOT EXISTS runs(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, started TEXT, epoch REAL, ended REAL,
                    source TEXT, dates TEXT, status TEXT, environment TEXT, stats TEXT DEFAULT '{}',
                    truncated INTEGER DEFAULT 0);
                CREATE TABLE IF NOT EXISTS events(
                    id INTEGER PRIMARY KEY AUTOINCREMENT, run INTEGER REFERENCES runs ON DELETE CASCADE,
                    level TEXT, local TEXT, safe TEXT);
                CREATE INDEX IF NOT EXISTS by_run ON events(run,id);
            ''')
            # 上次没有走到 finally，保留最后一条已提交事件的时间。
            db.execute("UPDATE runs SET status='interrupted' WHERE status='running'")
            self.prune(db)

    @contextmanager
    def connection(self):
        db = sqlite3.connect(self.path, timeout=1)
        try:
            db.row_factory = sqlite3.Row
            db.execute('PRAGMA foreign_keys=ON')
            db.execute('PRAGMA secure_delete=ON')
            with db:
                yield db
        finally:
            db.close()

    @staticmethod
    def prune(db):
        db.execute("DELETE FROM runs WHERE status!='running' AND ended < ?", (time.time() - KEEP_SECONDS,))
        limit = MAX_BYTES // db.execute('PRAGMA page_size').fetchone()[0]
        # FULL auto_vacuum 在事务提交时回收空页。先淘汰旧任务，单任务过大时按批截断。
        while db.execute('PRAGMA page_count').fetchone()[0] - db.execute('PRAGMA freelist_count').fetchone()[0] > limit:
            if db.execute("DELETE FROM runs WHERE id=(SELECT min(id) FROM runs WHERE status!='running') AND id < (SELECT max(id) FROM runs)").rowcount:
                continue
            if not db.execute('DELETE FROM events WHERE id IN (SELECT id FROM events ORDER BY id LIMIT 128)').rowcount:
                break
            db.execute('UPDATE runs SET truncated=1')

    def start(self, cfg, dates, source, environment):
        now = time.time()
        stamp = datetime.fromtimestamp(now, ZoneInfo(cfg.timezone)).strftime('%Y-%m-%d %H:%M:%S')
        label = ' 至 '.join([dates[0], dates[-1]]) if len(dates) > 1 else dates[0]
        with self.connection() as db:
            run = db.execute("INSERT INTO runs(started,epoch,ended,source,dates,status,environment) VALUES(?,?,?,?,?,'running',?)",
                             (stamp, now, now, source, label, environment)).lastrowid
            self.prune(db)
            return run

    def append(self, run, level, local, safe):
        with self.connection() as db:
            db.execute('INSERT INTO events(run,level,local,safe) VALUES(?,?,?,?)', (run, level, local, safe))
            db.execute('UPDATE runs SET ended=? WHERE id=?', (time.time(), run))
            self.prune(db)

    def update(self, run, status, stats):
        with self.connection() as db:
            db.execute('UPDATE runs SET ended=?,status=?,stats=? WHERE id=?',
                       (time.time(), status, json.dumps(stats, ensure_ascii=False), run))
            self.prune(db)

    def clear(self):
        with self.connection() as db:
            db.execute('DELETE FROM runs')

    def page(self, run='latest', level='', before=''):
        if level not in ('', 'INFO', 'WARN', 'ERROR'):
            raise ValueError('无效的日志等级')
        with self.connection() as db:
            self.prune(db)
            runs = [dict(row) for row in db.execute('SELECT id,started,source,dates,status,truncated FROM runs ORDER BY id DESC')]
            if run == 'latest':
                selected = runs[0] if runs else None
            else:
                number = parse_id(run)
                selected = next((row for row in runs if row['id'] == number), None)
                if not selected:
                    raise LookupError('日志不存在或已过期')
            number = selected['id'] if selected else 0
            counts = dict(db.execute('SELECT level,count(*) FROM events WHERE run=? GROUP BY level', (number,)))
            rows = db.execute('''SELECT id,level,local AS text FROM events WHERE run=? AND id<?
                                 AND (?='' OR level=?) ORDER BY id DESC LIMIT ?''',
                              (number, parse_id(before) if before else 2**63-1, level, level, PAGE + 1)).fetchall()
            return dict(runs=runs, run=selected, entries=[dict(row) for row in reversed(rows[:PAGE])],
                        has_more=len(rows)>PAGE, counts={'WARN': 0, 'ERROR': 0, **counts, 'total': sum(counts.values())},
                        warning=TRUNCATED if selected and selected['truncated'] else '')

    def export(self, run):
        number = parse_id(run)
        with self.connection() as db:
            self.prune(db)
            row = db.execute('SELECT * FROM runs WHERE id=?', (number,)).fetchone()
            if not row:
                raise LookupError('日志不存在或已过期')
            lines, causes = [], Counter()
            for event in db.execute('SELECT level,safe FROM events WHERE run=? ORDER BY id', (number,)):
                lines.append(event['safe'])
                if event['level'] != 'INFO':
                    found = re.search(r'HTTP [1-5]\d\d\b', event['safe']) or CAUSE.search(event['safe'])
                    causes[found.group() if found else ('其他错误' if event['level']=='ERROR' else '其他警告')] += 1
        elapsed = (time.time() if row['status']=='running' else row['ended']) - row['epoch']
        source = '定时' if row['source']=='scheduled' else '手动'
        result = ['观己 Gaze 诊断日志', f"任务  {source} · {row['dates']} · {STATUS[row['status']]}",
                  f"开始  {row['started']} · 耗时 {max(0, int(elapsed))} 秒", '', row['environment'], '', '任务统计']
        stats = json.loads(row['stats'])
        result.extend([f'{key}  {n}' for key, n in stats.items()] or ['暂无汇总'])
        result.extend(['', '异常摘要（按日志条数）', *([f'{k}  {n} 条' for k,n in causes.most_common()] or ['无']), '', '运行日志'])
        if row['truncated']:
            result.append(TRUNCATED)
        return '\n'.join(result + lines) + '\n'
