"""Age out generated daily exports, leaving SQLite and unrelated files untouched."""
import re
import stat
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo


def prune_reports(cfg, *, today=None, keep=None):
    days = cfg.render.retention_days
    result = {'removed': 0, 'bytes': 0, 'failed': 0}
    if not days:
        return result
    today = today or datetime.now(ZoneInfo(cfg.timezone)).date()
    cutoff = today - timedelta(days=days - 1)
    root = cfg.export_dir.absolute()
    patterns = []
    for template in {cfg.render.filename, '{date}-bilibili-daily'}:
        if template.count('{date}') == 1:
            before, after = template.split('{date}')
            patterns.append(re.compile(re.escape(before) + r'(\d{4}-\d\d-\d\d)' + re.escape(after) + r'\.(html|md)'))
    try:
        if not root.exists():
            return result
        for parent in (root, *root.parents):
            info = parent.lstat()
            if not stat.S_ISDIR(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                result['failed'] += 1
                return result
        for path in root.iterdir():
            match = next((m for pattern in patterns if (m := pattern.fullmatch(path.name))), None)
            if not match:
                continue
            day, ext = match.groups()
            try:
                if day == keep or date.fromisoformat(day) >= cutoff:
                    continue
            except ValueError:
                continue
            try:
                info = path.lstat()
                if info.st_nlink != 1 or not stat.S_ISREG(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400:
                    continue
                with path.open('rb') as stream:
                    head = stream.read(1024).replace(b'\r\n', b'\n')
                title = f'B站观看日报 · {day}'
                if ext == 'html':
                    if f'<title>{title}</title>'.encode() not in head:
                        continue
                elif not head.startswith(f'# {title}\n\n> '.encode()):
                    continue
                current = path.lstat()
                if (current.st_nlink != 1 or current.st_dev != info.st_dev or current.st_ino != info.st_ino or current.st_mtime_ns != info.st_mtime_ns
                        or current.st_size != info.st_size or current.st_mode != info.st_mode):
                    continue
                path.unlink()
                result['removed'] += 1
                result['bytes'] += info.st_size
            except FileNotFoundError:
                continue
            except OSError:
                result['failed'] += 1
    except OSError:
        result['failed'] += 1
    return result
