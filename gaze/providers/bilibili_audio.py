"""只取匿名单 P 的独立 AAC 音轨；提取器和下载在同一短生命周期子进程中。"""
from __future__ import annotations

import asyncio
import os
import re
import secrets
import shutil
import stat
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from urllib.parse import urlsplit

from gaze.core.media import ProviderStop

MAX_BYTES = 96 << 20
TIMEOUT = 180
_RISK = 42
_STAGES = {43: '平台返回重定向，未找到可用的同轨备用地址', 44: '无法确认视频身份、权限或分集时长',
           45: '无符合要求的独立 M4A 音轨', 46: '音轨下载或分片校验失败', 47: '音频容器校验失败',
           48: '网络超时', 49: '取音组件不可用', 50: '临时空间不足', 51: '音轨超过大小上限'}


class AudioError(RuntimeError, ValueError):
    def __init__(self, code):
        super().__init__('无法获取独立音轨')
        self.code = code
        self.detail = _STAGES[code]
_ERROR = '无法获取独立音轨'
_STOP = '平台限制音频访问，已停止'
_NAME = re.compile(r'gaze-bili-[a-f0-9]{32}\.m4a')
_API = 'https://api.bilibili.com/x/'


def _check(value):
    if not value:
        raise ValueError


def _validate(bvid, duration):
    _check(re.fullmatch(r'BV[0-9A-Za-z]{10}', bvid) and type(duration) is int and duration > 0)


def _safe_dir(path):
    info = path.lstat()
    return stat.S_ISDIR(info.st_mode) and not getattr(info, 'st_file_attributes', 0) & 0x400


def _lock(handle):
    # 父进程持有锁直到识别结束。Windows 字节锁避开音频本身，允许子进程读写。
    if os.name == 'nt':
        import msvcrt
        handle.seek(MAX_BYTES + 1)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)


def cleanup_stale(root: Path) -> None:
    tmp = root / 'tmp'
    with suppress(OSError):
        if not _safe_dir(root) or not _safe_dir(tmp):
            return
        for path in tmp.iterdir():
            with suppress(OSError):
                if not _NAME.fullmatch(path.name) or not stat.S_ISREG(path.lstat().st_mode):
                    continue
                with path.open('r+b') as handle:
                    _lock(handle)
                path.unlink()


async def _run(bvid, duration, path, cancelled):
    from gaze.asr.runtime import bundled_audio

    # 飞牛的应用和共享依赖由 PYTHONPATH 提供；不继承 Cookie、代理或密钥。
    env = {k: os.environ[k] for k in ('SYSTEMROOT', 'WINDIR', 'PYTHONPATH') if k in os.environ}
    bundled = bundled_audio()
    root = path.parent.parent
    for lib in ([bundled] if bundled else [root / 'lib', root / 'extractor']):
        if lib.is_dir() and _safe_dir(lib):
            env['PYTHONPATH'] = os.pathsep.join(filter(None, (str(lib), env.get('PYTHONPATH'))))
    env['YTDLP_NO_PLUGINS'] = '1'
    proc = await asyncio.create_subprocess_exec(
        sys.executable, '-B', '-s', '-m', 'gaze.providers.bilibili_audio', bvid, str(duration), str(path),
        env=env, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL)
    try:
        async with asyncio.timeout(TIMEOUT):
            while proc.returncode is None:
                if cancelled():
                    raise asyncio.CancelledError
                await asyncio.sleep(0.2)
            if cancelled():
                raise asyncio.CancelledError
            if proc.returncode == _RISK:
                raise ProviderStop(_STOP)
            if proc.returncode in _STAGES:
                raise AudioError(proc.returncode)
            _check(proc.returncode == 0 and 0 < path.stat().st_size <= MAX_BYTES)
    finally:
        if proc.returncode is None:
            with suppress(ProcessLookupError):
                proc.kill()
        await proc.wait()


@asynccontextmanager
async def audio_file(bvid: str, duration: int, root: Path,
                     cancelled: Callable[[], bool]) -> AsyncIterator[Path]:
    if cancelled():
        raise asyncio.CancelledError
    handle = None
    try:
        try:
            _validate(bvid, duration)
            root = root.absolute()
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            _check(_safe_dir(root))
            tmp = root / 'tmp'
            tmp.mkdir(mode=0o700, exist_ok=True)
            _check(_safe_dir(tmp))
            if shutil.disk_usage(tmp).free < MAX_BYTES + (16 << 20):
                raise AudioError(50)
            path = tmp / f'gaze-bili-{secrets.token_hex(16)}.m4a'
            handle = os.fdopen(
                os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600), 'r+b')
            _lock(handle)
            await _run(bvid, duration, path, cancelled)
        except (ProviderStop, AudioError):
            raise
        except TimeoutError:
            raise AudioError(48) from None
        except Exception:
            raise RuntimeError(_ERROR) from None
        yield path
    finally:
        if handle is not None:
            with suppress(OSError):
                handle.close()
            with suppress(OSError):
                path.unlink()


def _response_ok(response):
    if response.status_code in (403, 412, 429):
        raise ProviderStop(_STOP)
    if 300 <= response.status_code < 400:
        raise AudioError(43)
    _check(response.status_code in (200, 206))


def _select(formats):
    matches = []
    for fmt in formats:
        if (fmt.get('vcodec') != 'none' or fmt.get('ext') != 'm4a'
                or not str(fmt.get('acodec')).startswith('mp4a.') or fmt.get('has_drm')
                or fmt.get('fragments') or fmt.get('protocol', 'https') != 'https'):
            continue
        url = fmt.get('url') or ''
        parts = urlsplit(url)
        if (parts.scheme == 'https' and re.fullmatch(r'(?:[a-zA-Z0-9-]+\.)+bilivideo\.(com|cn)', parts.netloc)
                and parts.path.endswith(('.m4s', '.m4a')) and not parts.fragment
                and 0 < (fmt.get('filesize') or MAX_BYTES) <= MAX_BYTES):
            matches.append(fmt)
    if not matches:
        raise AudioError(45)
    return max(matches, key=lambda item: item.get('tbr') or 0)['url']


def _track(client, bvid, duration, *, backups=None):
    from yt_dlp.extractor.bilibili import BiliBiliIE

    class Anonymous(BiliBiliIE):
        # 只用 yt-dlp 的播放信息和 DASH 格式解析，不启动通用提取、下载、插件或后处理。
        is_logged_in = False

        def _download_json(self, url, video_id, *, query=None, **kwargs):
            _check(url in (_API + 'web-interface/nav', _API + 'player/wbi/playurl', _API + 'web-interface/view'))
            response = client.get(url, params=query)
            client.cookies.clear()
            _response_ok(response)
            result = response.json()
            if result.get('code') in (-352, -403, -412, 412, 429) or (result.get('data') or {}).get('v_voucher'):
                raise ProviderStop(_STOP)
            _check(result['code'] == 0 or (url.endswith('/nav') and result['code'] == -101))
            return result

    ie = Anonymous()
    meta = ie._download_json(_API + 'web-interface/view', bvid, query={'bvid': bvid})['data']
    _check(meta['bvid'] == bvid and meta['videos'] == 1 and meta['state'] == 0
           and not meta.get('redirect_url') and not meta.get('is_upower_exclusive'))
    _check(not any(meta['rights'].get(key) for key in ('is_stein_gate', 'pay', 'ugc_pay', 'is_cooperation_pay')))
    page, = meta['pages']
    _check(page['page'] == 1 and page['cid'] == meta['cid'] > 0 and abs(page['duration'] - duration) <= 2)
    play = ie._download_playinfo(bvid, page['cid'])
    _check(not play.get('is_preview') and abs(play['timelength'] / 1000 - duration) <= 2)
    tracks = (play.get('dash') or {}).get('audio') or []
    primary = _select(ie.extract_formats({'dash': {'audio': tracks}}))
    if backups is not None:
        for track in tracks:
            if primary not in (track.get('baseUrl'), track.get('base_url'), track.get('url')):
                continue
            candidates = track.get('backupUrl') or track.get('backup_url') or []
            if not isinstance(candidates, list):
                break
            for alt in candidates[:3]:
                if not isinstance(alt, str) or alt == primary or alt in backups:
                    continue
                try:
                    if urlsplit(alt).path.rsplit('/', 1)[-1] != urlsplit(primary).path.rsplit('/', 1)[-1]:
                        continue
                    _select([dict(vcodec='none', ext='m4a', acodec='mp4a.40.2', url=alt)])
                except ValueError:
                    continue
                backups.append(alt)
            break
    return primary


def _handlers(data):
    # 仅检查容器头，不能在压缩音频中直接搜索 vide/soun。
    while len(data) >= 8:
        size = int.from_bytes(data[:4], 'big')
        kind = data[4:8]
        _check(size >= 8)
        if kind in (b'moov', b'trak', b'mdia'):
            _check(size <= len(data))
            yield from _handlers(data[8:size])
        elif kind == b'hdlr':
            yield data[16:20]
        data = data[size:]


def _download(client, url, path):
    # CDN 需要闭区间 Range。每段严格校验总长、位置及实际字节数，拒绝重定向。
    offset, total = 0, None
    with path.open('r+b') as out:
        while total is None or offset < total:
            end = min(offset + (10 << 20), total or MAX_BYTES) - 1
            with client.stream('GET', url, headers={'Range': f'bytes={offset}-{end}'}) as response:
                client.cookies.clear()
                _response_ok(response)
                if response.status_code == 206:
                    match = re.fullmatch(r'bytes (\d+)-(\d+)/(\d+)', response.headers['content-range'])
                    start, last, size = map(int, match.groups())
                    _check(start == offset and start <= last <= end and last < size and total in (None, size))
                    total = size
                else:
                    _check(offset == 0)
                    total = int(response.headers['content-length'])
                    last = total - 1
                if total > MAX_BYTES:
                    raise AudioError(51)
                _check(total > 0)
                for chunk in response.iter_bytes(65536):
                    offset += len(chunk)
                    _check(offset <= last + 1)
                    out.write(chunk)
                _check(offset == last + 1)
        out.seek(0)
        header = out.read(1 << 20)
        if header[4:8] != b'ftyp' or list(_handlers(memoryview(header))) != [b'soun']:
            raise AudioError(47)


def _fetch(client, bvid, duration, path):
    import httpx
    backups = []
    try:
        primary = _track(client, bvid, duration, backups=backups)
    except (ProviderStop, AudioError, httpx.TimeoutException, ImportError):
        raise
    except Exception:
        raise AudioError(44) from None
    for url in (primary, *backups):
        try:
            _download(client, url, path)
            return
        except AudioError as exc:
            # 只重试首个字节前的跳转。绝不跟随 Location，也不拼接不同来源的分片。
            if exc.code != 43 or path.stat().st_size:
                raise
        except (ProviderStop, httpx.TimeoutException):
            raise
        except Exception:
            raise AudioError(46) from None
    raise AudioError(43)


def _worker(bvid, duration, path):
    import httpx
    _validate(bvid, duration)
    _check(_NAME.fullmatch(path.name) and path.parent.name == 'tmp' and stat.S_ISREG(path.lstat().st_mode))
    headers = {'Referer': f'https://www.bilibili.com/video/{bvid}', 'User-Agent': 'Mozilla/5.0',
               'Accept-Encoding': 'identity'}
    with httpx.Client(trust_env=False, follow_redirects=False, timeout=15, headers=headers) as client:
        try:
            _fetch(client, bvid, duration, path)
        except httpx.TimeoutException:
            raise AudioError(48) from None
        except ImportError:
            raise AudioError(49) from None


if __name__ == '__main__':
    try:
        _worker(sys.argv[1], int(sys.argv[2]), Path(sys.argv[3]))
    except ProviderStop:
        sys.exit(_RISK)
    except AudioError as exc:
        sys.exit(exc.code)
    except Exception:
        sys.exit(1)
