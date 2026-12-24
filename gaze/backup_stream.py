"""Disk-backed Gaze ZIP/ZIP64 transport. The caller owns the private preview workspace."""
from __future__ import annotations

import hashlib
import io
import json
import os
import shutil
import sqlite3
import stat
import struct
import tempfile
import zipfile
import zlib
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import MappingProxyType

from . import __version__, backup as b
from .backup import BackupError
from .storage import manager
from .storage.validation import MigrationError, UnsupportedVersion

_CHUNK = 1024 * 1024
_RESERVE = 16 * _CHUNK
_MAX_NAMES = 16 * _CHUNK
_SENTINEL = 0xffffffff


def _space(folder, needed):
    if shutil.disk_usage(folder).free < needed + _RESERVE:
        raise BackupError('备份临时空间不足，请释放磁盘空间后重试')


def _report(progress, stage, done, total):
    if progress is not None:
        progress(stage, done, total)


def _validate(path):
    try:
        return manager.validate_file(path)
    except UnsupportedVersion as exc:
        raise BackupError('数据库 schema 版本不受支持，请使用匹配或更新的观己版本') from exc
    except MigrationError as exc:
        raise BackupError('数据库不是受支持的 Gaze schema 或完整性检查失败') from exc


def _online_copy(path, dest, progress):
    b._check_parents(path)
    _space(dest.parent, 0)
    if not b._fs_entry(path):
        with closing(manager.open_database(dest)):
            pass
    else:
        for suffix in ('-wal', '-shm', '-journal'):
            b._fs_entry(path.with_name(path.name + suffix))
        with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=2)) as src:
            page = src.execute('PRAGMA page_size').fetchone()[0]
            size = src.execute('PRAGMA page_count').fetchone()[0] * page
            _space(dest.parent, size)
            _report(progress, 'snapshot', 0, size)

            def tick(status, left, total):
                if status in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise BackupError('数据库正在使用，无法获取快照')
                _space(dest.parent, left * page)
                _report(progress, 'snapshot', (total - left) * page, total * page)

            with closing(sqlite3.connect(dest)) as target:
                src.backup(target, pages=128, progress=tick)
                target.execute('PRAGMA journal_mode=DELETE')
    _validate(dest)


def _portable(name):
    b._member(name)
    for segment in name.rstrip('/').split('/')[2:]:
        key = segment.casefold()
        if (key.startswith(('.gaze-', '.env')) or key.endswith(('.migrations', '.toml'))
                or key in ('.asr', 'digest.sqlite3', 'digest.sqlite3-wal', 'digest.sqlite3-shm', 'digest.sqlite3-journal')):
            raise BackupError('缓存或导出目录中包含配置或私有数据，无法安全备份')


def _metadata(raw, parts, credentials):
    settings, secret = (b._settings(raw, b._FIELDS, credentials, project=True)
                        if 'settings' in parts else (None, False))
    payload = json.dumps({
        'format': b._FORMAT, 'version': 1, 'app_version': __version__,
        'created_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'parts': parts, 'credentials': secret, 'settings': settings,
    }, ensure_ascii=False, allow_nan=False).encode('utf-8')
    if len(payload) > b.MAX_SETTINGS_BYTES:
        raise BackupError('设置文件超过 256 KiB，请检查设置内容')
    return payload


def _compression(name):
    if name == b._DB or (name.startswith(b._TREES['exports']) and not name.endswith('/')
                         and not name.casefold().endswith(('.jpg', '.jpeg', '.png', '.webp', '.avif', '.gif', '.zip'))):
        return zipfile.ZIP_DEFLATED
    return zipfile.ZIP_STORED


def _write_archive(cfg, parts, payload, dest, progress):
    sizes, sources = {}, {}
    if 'database' in parts:
        db = dest.parent / 'snapshot.sqlite3'
        _online_copy(cfg.db_path, db, progress)
        sizes[b._DB], sources[b._DB] = db.stat().st_size, db
    for part, prefix in b._TREES.items():
        if part not in parts:
            continue
        root = cfg.data_dir / part
        if dest.absolute().is_relative_to(root.absolute()):
            raise BackupError('临时目录不能位于所选备份目录中')
        measured = b._collect_tree(root, prefix, 0, b.MAX_ENTRIES - len(sizes) - 1, measure=True)
        for name, size in measured.items():
            _portable(name)
            sizes[name] = size
            if not name.endswith('/'):
                sources[name] = root / name[len(prefix):]
    sizes[b._SETTINGS] = len(payload)
    names = sum(len(name.encode('utf-8')) for name in sizes)
    if len(sizes) > b.MAX_ENTRIES or names > _MAX_NAMES:
        raise BackupError('ZIP 条目或路径过多')
    b._check_names(sizes)
    methods = {name: _compression(name) for name in sizes}
    # Compression cannot be predicted from the input sizes. Preflight the
    # minimum and recheck the live budget before each write.
    minimum = sum(size if methods[name] == zipfile.ZIP_STORED else size // 1032
                  for name, size in sizes.items())
    _space(dest.parent, minimum + 2 * names + 160 * len(sizes) + 98)
    total = sum(sizes.values())
    done = 0
    _report(progress, 'archive', done, total)
    with zipfile.ZipFile(dest, 'x', allowZip64=True) as archive:
        for name, size in sizes.items():
            if name not in sources:
                archive.writestr(name, payload if name == b._SETTINGS else b'')
                done += size
                continue
            path = sources[name]
            b._check_parents(path)
            info = b._fs_entry(path)
            if info is None or info.st_nlink != 1 or info.st_size != size:
                raise BackupError('备份文件包含硬链接或已变化')
            entry = zipfile.ZipInfo(name)
            entry.file_size = size
            entry.compress_type = methods[name]
            with path.open('rb') as src, archive.open(entry, 'w') as dst:
                if not os.path.samestat(info, os.fstat(src.fileno())):
                    raise BackupError('备份文件已变化')
                left = size
                while left:
                    chunk = src.read(min(_CHUNK, left))
                    if not chunk:
                        raise BackupError('备份文件已变化')
                    _space(dest.parent, len(chunk))
                    dst.write(chunk)
                    left -= len(chunk)
                    done += len(chunk)
                    _report(progress, 'archive', done, total)
                if src.read(1) or os.fstat(src.fileno()).st_mtime_ns != info.st_mtime_ns:
                    raise BackupError('备份文件已变化')
    if b._DB in sources:
        sources[b._DB].unlink()  # Reclaim the private snapshot before encryption.
    _space(dest.parent, 0)
    _report(progress, 'archive', done, total)


def create_file(cfg, raw, output: Path, scope='data', credentials=False, password=None, progress=None) -> None:
    """Publish a complete file only; raw must be the file-only settings."""
    parts = b._parts(scope)
    pw = b._password_bytes(password)
    if type(credentials) is not bool or (credentials and (not pw or 'settings' not in parts)):
        raise BackupError('备份凭据需要选择设置并启用加密')
    try:
        payload = _metadata(raw, parts, credentials)
        b._check_parents(output)
        if b._fs_entry(output):
            raise BackupError('备份目标已存在')
        with tempfile.TemporaryDirectory(dir=output.parent, prefix='.gaze-create-') as folder:
            archive = Path(folder) / 'archive.zip'
            _write_archive(cfg, parts, payload, archive, progress)
            if pw:
                from . import backup_crypto
                _space(folder, backup_crypto.encrypted_size(archive.stat().st_size))
                encrypted = Path(folder) / 'encrypted'
                backup_crypto.encrypt_file(archive, encrypted, pw, progress=progress)
                archive = encrypted
            archive.chmod(0o600)
            os.link(archive, output)
    except (OSError, sqlite3.Error, MigrationError, ValueError, zipfile.LargeZipFile) as exc:
        raise BackupError('无法读取并创建备份') from exc


# Only the seekable, single-disk dialect emitted by Gaze. Parse the bounded
# directory ourselves: ZipFile allocates it in full before exposing infolist(),
# and ZipExtFile silently truncates inflated output at the declared file_size.
def _read(src, length):
    value = src.read(length)
    if len(value) != length:
        raise BackupError('备份 ZIP 已截断')
    return value


def _unpack(src, fmt):
    return struct.unpack(fmt, _read(src, struct.calcsize(fmt)))


def _directory(src):
    end = src.seek(0, os.SEEK_END) - 22
    if end < 0:
        raise BackupError('备份 ZIP 结尾无效')
    src.seek(end)
    sig, disk, start, here, count, size, offset, comment = _unpack(src, '<4s4H2IH')
    if sig != b'PK\x05\x06' or disk or start or here != count or comment:
        raise BackupError('备份 ZIP 目录无效')
    if end >= 76 and offset + size != end:
        src.seek(end - 20)
        locator, disk, pos, disks = _unpack(src, '<4sIQI')
        if locator != b'PK\x06\x07' or disk or disks != 1 or pos != end - 76:
            raise BackupError('备份 ZIP64 定位无效')
        src.seek(pos)
        sig, length, _, needed, disk, start, here, n, length64, off64 = _unpack(src, '<4sQ2H2I4Q')
        if (sig != b'PK\x06\x06' or length != 44 or needed != 45 or disk or start or here != n
                or count not in (n, 65535) or size not in (length64, _SENTINEL)
                or offset not in (off64, _SENTINEL)):
            raise BackupError('备份 ZIP64 目录无效')
        end, count, size, offset = pos, n, length64, off64
    if not 0 < count <= b.MAX_ENTRIES or offset + size != end or size > _MAX_NAMES + 74 * count:
        raise BackupError('备份 ZIP 目录无效或条目过多')
    return offset, end, count


def _wide(extra, *values):
    fields = values.count(_SENTINEL)
    if not fields and not extra:
        return values
    if not fields or extra[:4] != struct.pack('<HH', 1, fields * 8):
        raise BackupError('ZIP64 扩展字段无效')
    wide = iter(struct.unpack('<' + 'Q' * fields, extra[4:]))
    return tuple(next(wide) if value == _SENTINEL else value for value in values)


@dataclass(frozen=True, slots=True)
class _Entry:
    name: str
    offset: int
    method: int
    flags: int
    crc: int
    compressed: int
    size: int


def _index(src):
    offset, end, count = _directory(src)
    src.seek(offset)
    entries = []
    names = total = 0
    for _ in range(count):
        (sig, _, needed, flags, method, _, _, crc, compressed, size, length, extra,
         comment, disk, _, attr, pos) = _unpack(src, '<4s6H3I5H2I')
        names += length
        if (sig != b'PK\x01\x02' or names > _MAX_NAMES or not 0 < length <= 2048
                or extra > 28 or comment or disk or flags & ~0x800 or needed > 45
                or method not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            raise BackupError('ZIP 目录条目无效')
        name = _read(src, length).decode('utf-8' if flags else 'ascii')
        _portable(name)
        size, compressed, pos = _wide(_read(src, extra), size, compressed, pos)
        directory = name.endswith('/')
        if (stat.S_IFMT(attr >> 16) not in (0, stat.S_IFDIR if directory else stat.S_IFREG)
                or attr & 0x400 or (attr & 0x10 and not directory)
                or (directory and size) or (name == b._SETTINGS and size > b.MAX_SETTINGS_BYTES)
                or (method == zipfile.ZIP_STORED and compressed != size)):
            raise BackupError('ZIP 条目类型或大小无效')
        total += size
        # A DEFLATE match encodes at most 258 bytes with at least two bits.
        # Valid legacy snapshots may consist almost entirely of zero pages.
        if size > 1032 * compressed:
            raise BackupError('ZIP 压缩比异常，拒绝展开')
        entries.append(_Entry(name, pos, method, flags, crc, compressed, size))
    if src.tell() != end:
        raise BackupError('ZIP 目录长度不一致')
    # Gaze writes an entry for every directory. Bound the implicit prefix
    # inventory before constructing normalized names for conflict detection.
    directories = {e.name for e in entries if e.name.endswith('/')}
    for entry in entries:
        if entry.name not in (b._DB, b._SETTINGS, *b._TREES.values()):
            if entry.name.rstrip('/').rsplit('/', 1)[0] + '/' not in directories:
                raise BackupError('ZIP 缺少父目录条目')
    b._check_names(e.name for e in entries)
    return entries, offset, total


def _local(src, entry, limit):
    if src.tell() != entry.offset:
        raise BackupError('ZIP 条目位置无效')
    sig, needed, flags, method, _, _, crc, packed, size, length, extra = _unpack(src, '<4s5H3I2H')
    if (sig != b'PK\x03\x04' or needed > 45 or length > 2048 or extra > 20 or flags != entry.flags
            or method != entry.method or crc != entry.crc
            or _read(src, length) != entry.name.encode('utf-8')):
        raise BackupError('ZIP 本地条目与目录不一致')
    if (_wide(_read(src, extra), size, packed) != (entry.size, entry.compressed)
            or src.tell() + entry.compressed > limit):
        raise BackupError('ZIP 条目大小或位置不一致')


def _chunks(src, entry):
    left = entry.compressed
    inflater = zlib.decompressobj(-15) if entry.method == zipfile.ZIP_DEFLATED else None
    while left:
        # zlib copies unconsumed_tail on each output-limited call.
        data = _read(src, min(left, 65536 if inflater else _CHUNK))
        left -= len(data)
        if inflater is None:
            yield data
            continue
        while data:
            yield inflater.decompress(data, _CHUNK)
            if inflater.unused_data:
                raise BackupError('ZIP 条目包含多余数据')
            data = inflater.unconsumed_tail
    if inflater is not None and not inflater.eof:
        raise BackupError('ZIP 压缩数据不完整')


def _extract(src, folder, progress):
    entries, limit, total = _index(src)
    _space(folder, total)
    _report(progress, 'verify', 0, total)
    src.seek(0)
    files, digests, rows = {}, {}, []
    done = 0
    for i, entry in enumerate(entries):
        _local(src, entry, limit)
        name = entry.name
        path = None if name == b._SETTINGS or name.endswith('/') else folder / f'{i}.part'
        digest = hashlib.sha256()
        crc = size = 0
        with (path.open('xb') if path else io.BytesIO()) as target:
            for chunk in _chunks(src, entry):
                size += len(chunk)
                if size > entry.size:
                    raise BackupError('ZIP 展开大小不一致')
                if path:
                    _space(folder, len(chunk))
                target.write(chunk)
                digest.update(chunk)
                crc = zlib.crc32(chunk, crc)
                done += len(chunk)
                _report(progress, 'verify', done, total)
            if size != entry.size or crc != entry.crc:
                raise BackupError('ZIP 展开大小或 CRC 校验失败')
            files[name] = path if path else target.getvalue()
        if path:
            digests[name] = digest.hexdigest()
        rows.append({'name': name, 'size': size, 'sha256': digest.hexdigest()})
    if src.tell() != limit or done != total or b._SETTINGS not in files:
        raise BackupError('ZIP 数据长度不一致或缺少备份元数据')
    return files, digests, rows, total


def _preview(src, folder, encrypted, progress):
    files, digests, rows, total = _extract(src, folder, progress)
    meta, parts = b._parse_metadata(files[b._SETTINGS], encrypted)
    for part, prefix in b._TREES.items():
        if (prefix in files) != (part in parts) or (
                part not in parts and any(name.startswith(prefix) for name in files)):
            raise BackupError('备份范围和数据不一致')
    if (b._DB in files) != ('database' in parts):
        raise BackupError('备份范围和数据库不一致')
    database = None
    if b._DB in files:
        db = files[b._DB]
        database = {'schema_version': _validate(db), 'size': db.stat().st_size}
    manifest = {key: meta[key] for key in ('format', 'version', 'app_version', 'created_at', 'credentials')}
    manifest.update(scope=next((k for k, v in b.SCOPES.items() if v == parts), 'custom'),
                    encrypted=encrypted, credentials_included=meta['credentials'], parts=list(parts),
                    entries=rows, total_bytes=total, database=database, settings_included='settings' in parts)
    return manifest, b.ValidatedArchive(b._SEAL, encrypted, parts, MappingProxyType(files),
                                        digests=MappingProxyType(digests))


def inspect_file(path: Path, workspace: Path, password=None, progress=None) -> tuple[dict, b.ValidatedArchive]:
    """Authenticate before parsing; only retain validated files in the caller's workspace."""
    pw = b._password_bytes(password)
    try:
        b._check_parents(workspace)
        b._check_parents(path)
        if not b._fs_entry(workspace, directory=True) or any(workspace.iterdir()) or not b._fs_entry(path):
            raise BackupError('备份工作目录或文件无效')
        with path.open('rb') as source:
            encrypted = source.read(8) in (b'GAZEBK01', b'GAZEBK02')
        if encrypted != bool(pw):
            raise BackupError('加密备份需要密码' if encrypted else '明文备份不需要密码')
        with ExitStack() as cleanup:
            folder = Path(tempfile.mkdtemp(dir=workspace))
            cleanup.callback(shutil.rmtree, folder)
            if encrypted:
                from . import backup_crypto
                _space(folder, path.stat().st_size)
                plain = folder / 'plain.zip'
                backup_crypto.decrypt_file(path, plain, pw, progress=progress)
                path = plain
            with path.open('rb') as src:
                result = _preview(src, folder, encrypted, progress)
            if encrypted:
                plain.unlink()
            cleanup.pop_all()
            return result
    except (OSError, sqlite3.Error, ValueError, RecursionError, struct.error, zlib.error, EOFError) as exc:
        raise BackupError('备份归档已损坏或格式无效') from exc
