"""Portable Gaze backup policy, legacy byte API and staged restore.

Only the legacy in-memory API uses fixed archive/expanded byte limits.
The panel uses backup_stream for file-backed archives and backup_crypto for encrypted files.
Restore uses restartable undo, not a cross-filesystem crash-atomic
transaction. The caller must hold exclusive access to the configuration and
all data paths, including closing every SQLite connection before restore.
"""

from __future__ import annotations

import copy
import hashlib
import io
import json
import math
import os
import re
import sqlite3
import stat
import struct
import tempfile
import tomllib
import unicodedata
import zipfile
import zlib
from collections.abc import Mapping
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import __version__
from .config import DEFAULT_CONFIG, _ENV_OVERRIDES, Config
from .storage import manager
from .storage.schema import SCHEMA_VERSION
from .storage.validation import MigrationError, UnsupportedVersion, identify
from .store import Store

PARTS = ("database", "cache", "exports", "settings")
MAX_ARCHIVE_BYTES = 128 * 1024 * 1024
MAX_EXPANDED_BYTES = 256 * 1024 * 1024
SCOPES = {'data': PARTS[:3], 'settings': ('settings',), 'all': PARTS,
          'database': ('database',), 'compact': ('database', 'settings')}


MAX_ENTRIES = 65536
MAX_SETTINGS_BYTES = 256 * 1024
_MAGIC = b"GAZEBK01"
_DB = "data/digest.sqlite3"
_SETTINGS = "settings.json"
_TREES = {p: f"data/{p}/" for p in ("cache", "exports")}
_FORMAT = "gaze-backup"
_SEAL = object()
_SECRET = object()
_URL = object()
_SECRET_URL = object()
_FILENAME = object()
_NUM = (int, float)
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
_RANGES = {
    'retention_days': (0, 36500),
    'request_interval': (0, 300), 'request_jitter': (0, 300),
    'max_concurrency': (1, 64), 'max_retries': (1, 50), 'timeout': (0.1, 600),
    'temperature': (0, 2), 'max_tokens': (1, 1048576), 'request_timeout': (0.1, 3600),
    'chunk_chars': (800, 1000000), 'chunk_overlap': (0, 99999),
    'summary_target_chars': (200, 100000), 'max_daily_tokens': (0, 10 ** 9),
    'max_duration_sec': (1, 86400),
    'chunk_sec': (30, 86400), 'max_frames': (1, 2000), 'min_interval_sec': (1, 86400),
    'frame_long_edge': (256, 8192), 'frames_per_request': (1, 128),
    'run_when_transcript_chars_below': (0, 1000000), 'run_when_subtitle_coverage_below': (0, 1),
    'max_videos_per_day': (1, 10000), 'skip_under_sec': (0, 86400), 'skip_watched_under_sec': (0, 86400), 'trend_days': (0, 3650),
}

# No settings for deployment paths, panel auth/listeners or environment bindings.
_FIELDS = {
    "general": {"timezone": str},
    "bilibili": {"sessdata": _SECRET, "bili_jct": _SECRET, "buvid3": _SECRET,
                 "request_interval": _NUM, "request_jitter": _NUM,
                 "max_concurrency": int, "max_retries": int, "timeout": _NUM,
                 "risk_policy": ("backoff", "skip", "stop")},
    "llm": {"base_url": _URL, "api_key": _SECRET, "item_model": str,
            "digest_model": str, "vision_model": str, "temperature": _NUM,
            "max_tokens": int, "request_timeout": _NUM, "chunk_chars": int,
            "chunk_overlap": int, "summary_target_chars": int,
            "max_daily_tokens": int},
    "transcript": {"prefer": (list, "cc", "ai", "asr"), "asr": {
        "backend": ("local", "cloud", "none"),
        "local": {"model": _FILENAME, "device": str, "compute_type": str,
                  "max_duration_sec": int},
        "cloud": {"base_url": _URL, "api_key": _SECRET, "model": str, "chunk_sec": int},
    }},
    "vision": {"enabled": bool, "max_frames": int, "min_interval_sec": int,
               "sampling_profile": ("economy", "balanced", "detailed", "custom"),
               "deduplicate": bool, "crop_black_bars": bool,
               "scene_detect": bool, "frame_long_edge": int, "frames_per_request": int,
               "run_when_transcript_chars_below": int,
               "run_when_subtitle_coverage_below": _NUM},
    "digest": {"window": ("today", "yesterday"), "max_videos_per_day": int,
               "skip_under_sec": int, "skip_watched_under_sec": int,
               "trend_days": int, "include_trend": bool,
               "merge_repeats": bool},
    "render": {"formats": (list, "html", "markdown", "md"),
               "inline_thumbnails": bool, "filename": _FILENAME, "retention_days": int},
    "privacy": {"mask_creators": bool},
    "schedule": {"enabled": bool, "time": str, "days": (list, "mon", "tue", "wed", "thu",
                                                       "fri", "sat", "sun"),
                 "target": ("yesterday", "today"), "notify": bool, "catch_up": bool},
    "webhook": {"enabled": bool, "url": _SECRET_URL,
                "format": ("generic", "wecom", "dingtalk", "feishu", "slack"),
                "secret": _SECRET, "mode": ("summary", "full"), "timeout": _NUM,
                # Links can contain access tokens just like webhook destinations.
                "report_url": _SECRET_URL},
}


class BackupError(RuntimeError):
    """Invalid backup/input or an operation which could not safely complete."""


@dataclass(frozen=True, slots=True)
class ValidatedArchive:
    """Opaque input from inspect() or inspect_file(); keep any workspace private."""

    _seal: object = field(repr=False)
    encrypted: bool
    parts: tuple[str, ...]
    files: Mapping[str, bytes | Path] = field(repr=False)
    digests: Mapping[str, str] | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True)
class RestoreResult:
    restored: tuple[str, ...]
    skipped: tuple[str, ...]
    need_reopen_store: bool
    need_reload_config: bool
    need_restart: bool
    config_path: str | None
    backup_dirs: dict[str, str]


def _parts(value, default=PARTS):
    aliases = {**SCOPES, "full": PARTS, "db": ("database",)}
    if value is None:
        return tuple(default)
    if isinstance(value, str):
        value = (value,)
    elif isinstance(value, Mapping):
        if any(type(v) is not bool for v in value.values()):
            raise BackupError("备份范围无效")
        _parts(tuple(value))
        value = tuple(k for k, enabled in value.items() if enabled)
    if not isinstance(value, (tuple, list, set, frozenset)):
        raise BackupError("备份范围无效")
    selected = set()
    for part in value:
        if not isinstance(part, str) or (part not in aliases and part not in PARTS):
            raise BackupError("备份范围无效")
        selected.update(aliases.get(part, (part,)))
    if not selected:
        raise BackupError("请选择备份范围")
    return tuple(p for p in PARTS if p in selected)


def _password_bytes(password):
    if password is None:
        return b""
    if not isinstance(password, str) or len(password) > 1024:
        raise BackupError("备份密码无效")
    try:
        return password.encode("utf-8")
    except UnicodeError:
        raise BackupError("备份密码无效") from None


def _cipher(password, salt):
    try:
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        from cryptography.hazmat.primitives.kdf.scrypt import Scrypt
    except ImportError:
        raise BackupError("加密备份需要安装 cryptography") from None
    return AESGCM(Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(password))


def _valid_url(value, *, sensitive=False):
    if not value:
        return True  # Empty strings select application's defaults / unset.
    if any(ch.isspace() or ch == "\\" for ch in value):
        return False
    try:
        url = urlsplit(value)
        return (url.scheme in {"http", "https"} and bool(url.hostname)
                and url.username is None and url.password is None
                and (url.port is None or url.port > 0) and not url.fragment
                and (sensitive or "?" not in value))
    except ValueError:
        return False


def _settings(raw, fields, secrets, *, project=False):
    if not isinstance(raw, Mapping) or (not project and raw.keys() - fields.keys()):
        raise BackupError("备份设置包含未知字段或结构无效")
    out = {}
    has_secret = False
    for key, rule in fields.items():
        if key not in raw:
            continue
        value = raw[key]
        if isinstance(rule, dict):
            out[key], nested = _settings(value, rule, secrets, project=project)
            has_secret |= nested
            continue
        secret = rule in (_SECRET, _SECRET_URL)
        if secret and (not secrets or (project and value == "")):
            if project:
                continue
            raise BackupError("明文备份或未启用凭据的备份不能含凭据字段")
        valid = False
        if rule is bool:
            valid = type(value) is bool
        elif rule is int or rule == _NUM:
            low, high = _RANGES[key]
            valid = (type(value) in ((int,) if rule is int else _NUM)
                     and low <= value <= high and math.isfinite(value))
        elif rule in (str, _SECRET, _URL, _SECRET_URL, _FILENAME):
            valid = (isinstance(value, str) and len(value) <= 16384
                     and not any(unicodedata.category(c) in {"Cc", "Cs"} for c in value))
            if valid and rule in (_URL, _SECRET_URL):
                valid = _valid_url(value, sensitive=secret)
            elif valid and rule is _FILENAME:
                valid = bool(value) and value not in {".", ".."} and not any(c in value for c in '/\\:')
            if valid and key == 'filename':
                # Only the date placeholder is supported; do not evaluate
                # arbitrary Python format fields or platform path syntax.
                literal = value.replace('{date}', '2000-01-01')
                valid = bool(re.fullmatch(r'[\w .-]{1,120}', literal))
                if valid:
                    _member('data/exports/' + literal)
            if valid and key == "time":
                valid = bool(re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value))
            if valid and key == 'timezone':
                try:
                    ZoneInfo(value)
                except (ValueError, ZoneInfoNotFoundError):
                    valid = False
            if secret and not value:
                valid = False
        elif rule[0] is list:
            if project and isinstance(value, str):
                value = [value]
            # An empty weekday filter is the scheduler's normal “every day” value.
            valid = (isinstance(value, list) and (key == 'days' or bool(value)) and len(value) <= 16
                     and all(isinstance(v, str) and v in rule[1:] for v in value))
        else:
            valid = isinstance(value, str) and value in rule
        if not valid:
            raise BackupError(f"备份设置字段无效：{key}")
        out[key] = value
        has_secret |= secret
    return out, has_secret


def _json_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise BackupError("备份元数据包含重复字段")
        obj[key] = value
    return obj


def _fs_entry(path, *, directory=False):
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if (getattr(info, "st_file_attributes", 0) & _REPARSE
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))):
        raise BackupError("备份路径包含链接、特殊文件或类型冲突")
    return info


def _check_parents(path):
    # Do not resolve symlinks/junctions before checking them.
    for parent in reversed(path.absolute().parents):
        _fs_entry(parent, directory=True)


def _db_check(path):
    if path.stat().st_size > MAX_EXPANDED_BYTES:
        raise BackupError("数据库超过展开大小限制")
    try:
        return manager.validate_file(path)
    except UnsupportedVersion as exc:
        raise BackupError("数据库 schema 版本不受支持，请使用匹配或更新的观己版本") from exc
    except MigrationError as exc:
        raise BackupError("数据库不是受支持的 Gaze schema 或完整性检查失败") from exc


def _snapshot(path):
    _check_parents(path)
    if not _fs_entry(path):
        # A fresh installation has an empty database, not a missing component.
        with tempfile.TemporaryDirectory() as temp:
            dest = Path(temp) / "empty.sqlite3"
            with Store(dest):
                pass
            _db_check(dest)
            return dest.read_bytes()
    for suffix in ("-wal", "-shm", "-journal"):
        _fs_entry(path.with_name(path.name + suffix))
    with tempfile.TemporaryDirectory() as temp:
        dest = Path(temp) / "snapshot.sqlite3"
        with closing(sqlite3.connect(path.absolute().as_uri() + "?mode=ro", uri=True, timeout=2)) as source:
            page_size = source.execute("PRAGMA page_size").fetchone()[0]
            if source.execute("PRAGMA page_count").fetchone()[0] * page_size > MAX_EXPANDED_BYTES:
                raise BackupError("数据库超过展开大小限制")

            def progress(status, remaining, total):
                if total * page_size > MAX_EXPANDED_BYTES:
                    raise BackupError("数据库超过展开大小限制")
                if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise BackupError("数据库正在使用，无法获取快照")

            with closing(sqlite3.connect(dest)) as target:
                source.backup(target, pages=128, progress=progress)
                target.execute("PRAGMA journal_mode=DELETE")
        _db_check(dest)
        return dest.read_bytes()


_RESERVED = re.compile(r"(?:con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³])(?:\.|$)", re.I)


def _member(name):
    if name in (_DB, _SETTINGS):
        return
    if len(name) > 512 or not any(name.startswith(p) for p in _TREES.values()):
        raise BackupError("ZIP 包含白名单之外的路径")
    pieces = name.removesuffix("/").split("/")
    if len(pieces) > 18 or any(
        not part or part in {".", ".."} or part.endswith((".", " "))
        or _RESERVED.match(part) or any(c in part for c in ':\\<>"|?*')
        or any(unicodedata.category(c) in {"Cc", "Cs"} for c in part)
        for part in pieces
    ):
        raise BackupError("ZIP 包含不安全的路径")


def _check_names(names):
    seen, paths = set(), {}
    for name in names:
        _member(name)
        if name in seen:
            raise BackupError("ZIP 包含重复条目")
        seen.add(name)
        pieces = name.removesuffix("/").split("/")
        for i in range(1, len(pieces) + 1):
            original = "/".join(pieces[:i])
            folded = unicodedata.normalize("NFKC", original).casefold()
            item = (original, i < len(pieces) or name.endswith("/"))
            if paths.setdefault(folded, item) != item:
                raise BackupError("ZIP 包含冲突路径")


def _collect_tree(root, prefix, remaining, entry_limit, *, measure=False):
    _check_parents(root)
    result = {prefix: 0 if measure else b""}
    if not _fs_entry(root, directory=True):
        return result
    stack = [(root, prefix)]
    while stack:
        directory, base = stack.pop()
        with os.scandir(directory) as entries:
            for entry in entries:
                if len(result) >= entry_limit:
                    raise BackupError("ZIP 条目过多")
                path = Path(entry.path)
                name = base + entry.name
                if entry.is_dir(follow_symlinks=False):
                    _fs_entry(path, directory=True)
                    _member(name + "/")
                    result[name + "/"] = 0 if measure else b""
                    stack.append((path, name + "/"))
                else:
                    info = _fs_entry(path)
                    _member(name)
                    if info is None:
                        raise BackupError('文件已变化，请刷新后重试')
                    if measure:
                        result[name] = info.st_size
                        continue
                    if info.st_size > remaining:
                        raise BackupError(_expanded_error())
                    with path.open("rb") as f:
                        data = f.read(info.st_size + 1)
                    if len(data) != info.st_size:
                        raise BackupError('文件已变化，请刷新后重试')
                    remaining -= len(data)
                    result[name] = data
    return result


def _expanded_error():
    return f'所选内容展开后超过 {MAX_EXPANDED_BYTES // 1048576} MiB，可选择仅数据库或数据库和设置，跳过缓存和导出文件。'


def available_scopes(admin):
    return [key for key, parts in SCOPES.items() if admin or 'settings' not in parts]


# Match only filenames generated by the preview sampler and cover renderers.
_CACHE_FILES = {
    'snapshots': re.compile(r'snapshots/(?:snapshots/)?BV[A-Za-z0-9]{10}-p\d+-s\d+-[a-f0-9]{12}\.jpg'),
    'frames': re.compile(r'frames/(BV[A-Za-z0-9]{10})/(?:preview-\d+|\1_\d+)\.jpg'),
    'covers': re.compile(r'covers/(?:thumb-[a-f0-9]{32}\.img|aHR0c[A-Za-z0-9_=-]{10,75}\.(?:jpg|jpeg|png|webp|avif))'),
}


def cache_inventory(cfg):
    entries = _collect_tree(cfg.cache_dir, _TREES['cache'], 0, MAX_ENTRIES, measure=True)
    groups = {key: {} for key in _CACHE_FILES}
    for name, size in entries.items():
        relative = name[len(_TREES['cache']):]
        for key, pattern in _CACHE_FILES.items():
            if pattern.fullmatch(relative):
                groups[key][relative] = size
                break
    return sum(entries.values()), groups


def clear_cache(cfg, kinds):
    if not isinstance(kinds, list) or not kinds or len(kinds) > len(_CACHE_FILES) or any(
            not isinstance(k, str) or k not in _CACHE_FILES for k in kinds):
        raise BackupError('请选择有效的缓存类型')
    _, groups = cache_inventory(cfg)
    removed = freed = failed = 0
    for key in set(kinds):
        for relative in groups[key]:
            path = cfg.cache_dir / relative
            try:
                _check_parents(path)
                info = _fs_entry(path)
                if info is not None:
                    path.unlink()
                    removed += 1
                    freed += info.st_size
            except (OSError, BackupError):
                failed += 1
    return {'removed': removed, 'bytes': freed, 'failed': failed}


def storage_sizes(cfg: Config, *, details=False):
    """Measure the SQLite snapshot (including committed WAL pages) and optional trees."""
    sizes = {'database': None, 'cache': None, 'exports': None}
    path = cfg.db_path
    try:
        _check_parents(path)
        if _fs_entry(path):
            for suffix in ('-wal', '-shm', '-journal'):
                _fs_entry(path.with_name(path.name + suffix))
            with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=1)) as db:
                db.execute('BEGIN')
                sizes['database'] = (db.execute('PRAGMA page_count').fetchone()[0]
                                     * db.execute('PRAGMA page_size').fetchone()[0])
        else:
            sizes['database'] = 0
    except (BackupError, OSError, sqlite3.Error):
        pass
    if details:
        sizes['cleanable'] = None
    for part, prefix in _TREES.items():
        try:
            if details and part == 'cache':
                sizes[part], groups = cache_inventory(cfg)
                sizes['cleanable'] = {k: sum(files.values()) for k, files in groups.items()}
                continue
            sizes[part] = sum(_collect_tree(cfg.data_dir / part, prefix, 0, MAX_ENTRIES, measure=True).values())
        except (BackupError, OSError):
            pass
    return sizes


def create(cfg: Config, raw, scope="data", credentials=False, password=None) -> bytes:
    """Create a backup from file-only raw settings (do not pass env-merged cfg.raw)."""
    selected = _parts(scope)
    pw = _password_bytes(password)
    if type(credentials) is not bool or (credentials and (not pw or "settings" not in selected)):
        raise BackupError("备份凭据需要选择设置并启用加密")
    try:
        files = {}
        if "database" in selected:
            snapshot = _snapshot(cfg.db_path)
            if snapshot is not None:
                files[_DB] = snapshot
        for part, prefix in _TREES.items():
            if part in selected:
                files.update(_collect_tree(cfg.data_dir / part, prefix,
                                           MAX_EXPANDED_BYTES - sum(map(len, files.values())),
                                           MAX_ENTRIES - len(files) - 1))
        settings, has_secret = (_settings(raw, _FIELDS, credentials, project=True)
                                if "settings" in selected else (None, False))
        parts = tuple(p for p in selected if p != "database" or _DB in files)
        if not parts:
            raise BackupError("没有可备份的数据")
        files[_SETTINGS] = json.dumps({
            "format": _FORMAT, "version": 1, "app_version": __version__,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "parts": parts, "credentials": has_secret, "settings": settings,
        }, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if len(files[_SETTINGS]) > MAX_SETTINGS_BYTES:
            raise BackupError('设置文件超过 256 KiB，请检查设置内容')
        if len(files) > MAX_ENTRIES:
            raise BackupError('ZIP 条目过多')
        if sum(map(len, files.values())) > MAX_EXPANDED_BYTES:
            raise BackupError(_expanded_error())
        _check_names(files)
        out = io.BytesIO()
        with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED, allowZip64=False) as archive:
            for name, data in files.items():
                archive.writestr(name, data)
        blob = out.getvalue()
        if len(blob) + (52 if pw else 0) > MAX_ARCHIVE_BYTES:
            raise BackupError(f'压缩后超过 {MAX_ARCHIVE_BYTES // 1048576} MiB，请缩小备份范围。')
        if pw:
            salt, nonce = os.urandom(16), os.urandom(12)
            header = _MAGIC + salt + nonce
            blob = header + _cipher(pw, salt).encrypt(nonce, blob, header)
        return blob
    except (OSError, sqlite3.Error, UnicodeError, zipfile.LargeZipFile) as exc:
        raise BackupError("无法读取并创建备份") from exc


def _parse_metadata(payload, encrypted):
    obj = json.loads(payload.decode("utf-8"), object_pairs_hook=_json_pairs)
    keys = {"format", "version", "app_version", "created_at", "parts", "credentials", "settings"}
    if (type(obj) is not dict or obj.keys() != keys or obj["format"] != _FORMAT
            or type(obj["version"]) is not int or obj["version"] != 1
            or not isinstance(obj["app_version"], str)
            or not re.fullmatch(r"[0-9A-Za-z.+-]{1,64}", obj["app_version"])
            or not isinstance(obj["created_at"], str)
            or not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", obj["created_at"])
            or type(obj["credentials"]) is not bool or (obj["credentials"] and not encrypted)
            or not isinstance(obj["parts"], list)):
        raise BackupError("备份元数据无效或版本不受支持")
    datetime.fromisoformat(obj["created_at"])
    parts = _parts(obj["parts"])
    if list(parts) != obj["parts"]:
        raise BackupError("备份范围无效")
    if "settings" in parts:
        _, has_secret = _settings(obj["settings"], _FIELDS, encrypted and obj["credentials"])
    else:
        if obj["settings"] is not None:
            raise BackupError("备份范围和设置不一致")
        has_secret = False
    if obj["credentials"] != has_secret:
        raise BackupError("备份凭据标志与内容不一致")
    return obj, parts


def _bound_directory(blob):
    # zipfile constructs every ZipInfo before exposing infolist(). Count the
    # actual directory records first; do not trust just the declared count.
    try:
        end = len(blob) - 22
        if end < 0 or blob[end:end + 4] != b'PK\x05\x06':
            raise BackupError('备份 ZIP 结尾无效')
        disk, disk_start, here, count, size, cursor, comment = struct.unpack_from('<4H2IH', blob, end + 4)
        if disk or disk_start or comment or count != here or count > MAX_ENTRIES or cursor + size != end:
            raise BackupError('备份 ZIP 目录无效或条目过多')
        for _ in range(count):
            if cursor + 46 > end or blob[cursor:cursor + 4] != b'PK\x01\x02':
                raise BackupError('备份 ZIP 目录无效')
            cursor += 46 + sum(struct.unpack_from('<3H', blob, cursor + 28))
        if cursor != end:
            raise BackupError('备份 ZIP 目录长度不一致')
    except struct.error:
        raise BackupError('备份 ZIP 目录已损坏') from None


def inspect(blob: bytes, password=None) -> tuple[dict, ValidatedArchive]:
    """Validate bytes and return a preview with no settings or secret values."""
    if type(blob) is not bytes or len(blob) > MAX_ARCHIVE_BYTES:
        raise BackupError("备份超过归档大小限制或格式无效")
    encrypted = blob.startswith(_MAGIC)
    pw = _password_bytes(password)
    if encrypted:
        if not pw or len(blob) <= 52:
            raise BackupError("加密备份需要密码或文件已损坏")
        cipher = _cipher(pw, blob[8:24])
        from cryptography.exceptions import InvalidTag
        try:
            blob = cipher.decrypt(blob[24:36], blob[36:], blob[:36])
        except InvalidTag:
            raise BackupError("备份密码错误或归档已损坏") from None
    elif pw:
        raise BackupError("明文备份不需要密码")
    if not blob.startswith(b"PK\x03\x04"):
        raise BackupError("备份不是有效 ZIP")
    _bound_directory(blob)
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as archive:
            infos = archive.infolist()
            if len(infos) > MAX_ENTRIES or sum(i.file_size for i in infos) > MAX_EXPANDED_BYTES:
                raise BackupError("备份超过展开大小或条目数量限制")
            _check_names(i.orig_filename for i in infos)
            files = {}
            total = 0
            for entry in infos:
                name = entry.filename
                mode = stat.S_IFMT(entry.external_attr >> 16)
                if (name != entry.orig_filename or entry.flag_bits & 0x1
                        or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
                        or mode not in (0, stat.S_IFDIR if entry.is_dir() else stat.S_IFREG)
                        or (entry.is_dir() and entry.file_size != 0)
                        or (name == _SETTINGS and entry.file_size > MAX_SETTINGS_BYTES)):
                    raise BackupError("ZIP 条目类型或大小无效")
                with archive.open(entry) as file:
                    data = file.read(entry.file_size + 1)
                total += len(data)
                if len(data) != entry.file_size or total > MAX_EXPANDED_BYTES:
                    raise BackupError("ZIP 展开大小不一致")
                files[name] = data
        if _SETTINGS not in files:
            raise BackupError("缺少备份元数据")
        meta, parts = _parse_metadata(files[_SETTINGS], encrypted)
        for part, prefix in _TREES.items():
            if (prefix in files) != (part in parts) or (
                part not in parts and any(name.startswith(prefix) for name in files)
            ):
                raise BackupError("备份范围和数据不一致")
        if (_DB in files) != ("database" in parts):
            raise BackupError("备份范围和数据库不一致")
        db_schema_version = None
        if _DB in files:
            with tempfile.TemporaryDirectory() as temp:
                path = Path(temp) / "check.sqlite3"
                path.write_bytes(files[_DB])
                db_schema_version = _db_check(path)
        manifest = {k: meta[k] for k in ("format", "version", "app_version", "created_at", "credentials")}
        manifest.update(
            scope=next((key for key, value in SCOPES.items() if value == parts), 'custom'),
            encrypted=encrypted, credentials_included=meta["credentials"], parts=list(parts),
            entries=[{"name": n, "size": len(d), "sha256": hashlib.sha256(d).hexdigest()}
                     for n, d in files.items()], total_bytes=total,
            database={"schema_version": db_schema_version, "size": len(files[_DB])} if _DB in files else None,
            settings_included="settings" in parts,
        )
        return manifest, ValidatedArchive(_SEAL, encrypted, parts, MappingProxyType(files))
    except (OSError, sqlite3.Error, ValueError, RecursionError, zipfile.BadZipFile,
            NotImplementedError, zlib.error, EOFError) as exc:
        raise BackupError("备份归档已损坏或格式无效") from exc


def _at(obj, path):
    for key in path:
        if not isinstance(obj, Mapping):
            return None
        obj = obj.get(key)
    return obj


def _omit(obj, path):
    node = _at(obj, path[:-1])
    if isinstance(node, dict):
        node.pop(path[-1], None)


def portable_settings(raw):
    """The panel migrates Bilibili request preferences, never the login itself."""
    if not isinstance(raw, Mapping) or not isinstance(raw.get('bilibili', {}), Mapping):
        raise BackupError('备份设置结构无效')
    if 'bilibili' not in raw:
        return raw
    preferences = {key: raw['bilibili'][key] for key, kind in _FIELDS['bilibili'].items()
                   if kind is not _SECRET and key in raw['bilibili']}
    return {**raw, 'bilibili': preferences}


def _merge_settings(raw, incoming):
    if not isinstance(raw, Mapping):
        raise BackupError("当前配置无效")
    changed = copy.deepcopy(incoming)
    _omit(changed, ("general", "data_dir"))
    protected = {path for env, path in _ENV_OVERRIDES.items() if os.environ.get(env)}
    for parent in (("llm",), ("transcript", "asr", "cloud")):
        selector = (_at(raw, parent + ("api_key_env",))
                    or _at(DEFAULT_CONFIG, parent + ("api_key_env",)))
        if isinstance(selector, str) and os.environ.get(selector):
            protected.add(parent + ("api_key",))

    # Never associate an archived key with a different effective endpoint, or
    # associate an existing (including environment-controlled) key with a new
    # endpoint. A partial archive cannot establish that pairing.
    for parent, endpoint, key in (
        (("llm",), "base_url", "api_key"),
        (("transcript", "asr", "cloud"), "base_url", "api_key"),
        (("webhook",), "url", "secret"),
    ):
        address, secret = parent + (endpoint,), parent + (key,)
        new_address, new_key = _at(incoming, address), _at(incoming, secret)
        current_key = _at(raw, secret)
        paired = new_address is not None and bool(new_key)
        # Restoring the address is safe when neither side carries a key: there is
        # nothing that could be sent to the wrong endpoint. Otherwise the address
        # is only imported together with its own key.
        unkeyed = bool(new_address) and not new_key and not current_key
        # Webhook URLs are themselves credentials; unsigned destinations may
        # be imported only if they cannot inherit an existing signing secret.
        if endpoint == "url" and new_address and not current_key:
            paired = True
        if address in protected or secret in protected or not (paired or unkeyed):
            _omit(changed, address)
            _omit(changed, secret)
            if endpoint == "url":
                _omit(changed, parent + ("format",))
                _omit(changed, parent + ("enabled",))

    for path in protected:
        _omit(changed, path)

    def merge(target, patch):
        for key, value in patch.items():
            if isinstance(value, dict):
                if value:
                    current = target.setdefault(key, {})
                    if not isinstance(current, dict):
                        raise BackupError("当前配置与备份设置结构冲突")
                    merge(current, value)
            else:
                target[key] = value
        return target

    return merge(copy.deepcopy(dict(raw)), changed)


def _toml_bytes(data):
    """Serialize TOML values without importing the web package or app."""
    from datetime import date, time

    def quote(value):
        return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")

    def encode(value):
        if isinstance(value, str):
            return quote(value)
        if type(value) is bool:
            return "true" if value else "false"
        if type(value) in (int, float):
            return str(value)
        if isinstance(value, (datetime, date, time)):
            return value.isoformat()
        if isinstance(value, list):
            return "[" + ", ".join(map(encode, value)) + "]"
        if isinstance(value, Mapping):
            return "{ " + ", ".join(f"{quote(k)} = {encode(v)}" for k, v in value.items()) + " }"
        raise BackupError("无法安全写出当前 TOML 配置")

    lines = []

    def emit(table, path):
        if path:
            lines.append("[" + ".".join(map(quote, path)) + "]")
        for key, value in table.items():
            if not isinstance(value, Mapping):
                lines.append(f"{quote(key)} = {encode(value)}")
        for key, value in table.items():
            if isinstance(value, Mapping):
                emit(value, path + (key,))

    emit(data, ())
    text = "\n".join(lines) + "\n"
    tomllib.loads(text)  # Never swap in configuration the loader cannot read.
    return text.encode("utf-8")


def recover_interrupted(cfg: Config, config_path) -> bool:
    """Before creating trees or opening SQLite. Reload config on True."""
    from .storage.restore_guard import recover
    return recover(cfg, config_path)


@contextmanager
def _read_account_db(path, *, staged=False):
    """Inspect a verified schema without initialization, migrations or sidecar creation."""
    _check_parents(path)
    info = _fs_entry(path)
    wal, shm, journal = (_fs_entry(path.with_name(path.name + suffix))
                         for suffix in ('-wal', '-shm', '-journal'))
    if (staged and not info) or ((staged or not info) and (wal or shm or journal)):
        raise BackupError('无法核对数据库归属，请先检查数据文件')
    if not info:
        yield None
        return
    has_frames = wal is not None and wal.st_size > 0
    if journal or (has_frames and not shm):
        raise BackupError('本机数据库事务尚未完成，请先重启观己再恢复')
    # Never ignore live, uncheckpointed owner changes. Only use immutable for
    # standalone files so SQLite doesn't recreate WAL/SHM during the check.
    # A completed online backup may leave an empty WAL and SHM. Opening even
    # the read-only pager for an empty WAL can update the SHM file on Windows.
    uri = path.absolute().as_uri() + ('?mode=ro' if has_frames else '?mode=ro&immutable=1')
    with closing(sqlite3.connect(uri, uri=True, timeout=2)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA query_only=ON')
        db.execute('BEGIN')
        identify(db)
        yield db


def _same_unbound_history(live, incoming):
    """Only allow an exact history round trip when neither database has an owner."""
    from itertools import zip_longest

    # Both snapshots must agree on the media IDs behind each event as well as
    # the event and report contents. Compare incrementally, not whole tables.
    for table in ('media_items', 'watch_events', 'daily_digests'):
        sql = f'SELECT * FROM {table} ORDER BY rowid'
        if any(a != b for a, b in zip_longest(live.execute(sql), incoming.execute(sql))):
            return False
    return True


def _check_restore_owner(cfg, staged):
    from .account_owner import AccountError, has_history, owner, parse_uid

    try:
        with _read_account_db(cfg.db_path) as live, _read_account_db(staged, staged=True) as incoming:
            source_uid = owner(incoming)
            target_uid = owner(live) if live is not None else None
            configured = cfg.bilibili.account_uid
            configured_uid = parse_uid(configured) if configured else None
            if (target_uid is not None and configured_uid is not None and target_uid != configured_uid):
                raise BackupError('本机登录与数据库归属不一致，请先核对 B 站账号')
            if target_uid is None and live is not None and has_history(live):
                if configured_uid is not None or source_uid is not None or not _same_unbound_history(live, incoming):
                    raise BackupError('本机已有未核对的历史，请先核对 B 站账号再恢复')
                return
            expected = target_uid or configured_uid
            if expected is not None:
                if source_uid is None:
                    raise BackupError('备份数据库未绑定账号，不能覆盖已核对的本机账号数据')
                if source_uid != expected:
                    raise BackupError('备份数据库属于其他 B 站账号，无法覆盖本机数据')
            elif source_uid is not None and cfg.bilibili.has_login:
                raise BackupError('请先核对本机 B 站登录账号再恢复已绑定的数据库')
    except (AccountError, MigrationError, sqlite3.Error, TypeError, ValueError) as exc:
        raise BackupError('无法核对数据库归属，已停止恢复') from exc


def restore(checked, cfg: Config, current_raw, config_path, parts=None, progress=None, *, protect_account=False) -> RestoreResult:
    """Stage selected components beside their destinations, then swap them in.

    All existing targets (including WAL/SHM/rollback journals) are moved into
    private same-filesystem backups. They remain recoverable after success.
    Call only with all Gaze activity excluded and SQLite connections closed.
    """
    if not isinstance(checked, ValidatedArchive) or checked._seal is not _SEAL:
        raise BackupError("请先验证备份归档")
    requested = _parts(parts, checked.parts)
    selected = tuple(p for p in requested if p in checked.parts)
    skipped = tuple(p for p in requested if p not in checked.parts)
    if not selected:
        raise BackupError("所选部件不在备份中")

    from .storage.restore_guard import transaction

    try:
        files = dict(checked.files)
        _check_names(files)
        if 'settings' in selected:
            metadata, _ = _parse_metadata(files[_SETTINGS], checked.encrypted)
            incoming = portable_settings(metadata['settings']) if protect_account else metadata['settings']
            files[_SETTINGS] = _toml_bytes(_merge_settings(current_raw, incoming))
        sizes = dict.fromkeys(selected, 0)
        stats = {}
        total = done = 0
        for name, value in files.items():
            part = 'database' if name == _DB else 'settings' if name == _SETTINGS else name.split('/')[1]
            if part not in selected:
                continue
            if isinstance(value, Path):
                _check_parents(value)
                info = _fs_entry(value)
                if not info or info.st_nlink != 1:
                    raise BackupError('备份暂存文件已变化，请重新验证')
                stats[name] = info
                length = info.st_size
            else:
                length = len(value)
            total += length
            sizes[part] += length + 4096

        def copy_entry(name, dest):
            nonlocal done
            data = files[name]
            disk = isinstance(data, Path)
            digest = hashlib.sha256()
            _check_parents(dest)
            if disk:
                _check_parents(data)
                if not _fs_entry(data):
                    raise BackupError('备份暂存文件已变化，请重新验证')
            with (data.open('rb') if disk else io.BytesIO(data)) as source:
                if disk and not os.path.samestat(stats[name], os.fstat(source.fileno())):
                    raise BackupError('备份暂存文件已变化，请重新验证')
                fd = os.open(dest, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                with os.fdopen(fd, 'wb') as out:
                    remaining = stats[name].st_size if disk else len(data)
                    while remaining:
                        chunk = source.read(min(1 << 20, remaining))
                        if not chunk:
                            raise BackupError('备份暂存文件不完整，请重新验证')
                        out.write(chunk)
                        digest.update(chunk)
                        remaining -= len(chunk)
                        done += len(chunk)
                        if progress:
                            progress('restore_copy', done, total)
                    if source.read(1) or (disk and checked.digests is not None
                                          and digest.hexdigest() != checked.digests.get(name)):
                        raise BackupError('备份暂存文件校验失败，请重新验证')
                    out.flush()
                    os.fsync(out.fileno())
                if disk:
                    current = _fs_entry(data)
                    if (not current or not os.path.samestat(stats[name], current)
                            or current.st_mtime_ns != stats[name].st_mtime_ns or current.st_nlink != 1):
                        raise BackupError('备份暂存文件已变化，请重新验证')

        with transaction(cfg, config_path, selected, sizes, progress) as (roots, retained):
            if progress:
                progress('restore_copy', 0, total)
            if 'database' in selected:
                staged = roots['database'] / 'new'
                copy_entry(_DB, staged)
                # Upgrade only the private copy. No active target has been moved yet.
                try:
                    if manager.prepare_restore(staged) != SCHEMA_VERSION:
                        raise BackupError("备份数据库未升级到当前版本，原有数据未更改")
                except (MigrationError, sqlite3.Error) as exc:
                    raise BackupError("备份数据库升级或校验失败，原有数据未更改") from exc
                if protect_account:
                    _check_restore_owner(cfg, staged)
                # A rebuilt database can grow. Count only trees selected for restore.
                prefixes = tuple(_TREES[p] for p in selected if p in _TREES)
                if not stats:
                    other_bytes = sum(len(data) for name, data in checked.files.items()
                                      if name == _SETTINGS or name.startswith(prefixes))
                    if staged.stat().st_size + other_bytes > MAX_EXPANDED_BYTES:
                        raise BackupError("迁移后备份超过展开大小限制，原有数据未更改")
            for part, prefix in _TREES.items():
                if part not in selected:
                    continue
                tree = roots[part] / "new"
                tree.mkdir()
                for name in files:
                    if not name.startswith(prefix) or name == prefix:
                        continue
                    dest = tree.joinpath(*name[len(prefix):].removesuffix("/").split("/"))
                    _check_parents(dest)
                    if name.endswith("/"):
                        dest.mkdir(parents=True, exist_ok=True)
                    else:
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        copy_entry(name, dest)
            if 'settings' in selected:
                copy_entry(_SETTINGS, roots['settings'] / 'new')
    except (OSError, ValueError, TypeError, MigrationError) as exc:
        raise BackupError("恢复失败，原有数据未更改或已回滚") from exc
    reopen = "database" in selected
    reload = "settings" in selected
    return RestoreResult(selected, skipped, reopen, reload, reopen or reload,
                         str(Path(config_path).absolute()) if reload else None, retained)
