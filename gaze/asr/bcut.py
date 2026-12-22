"""必剪授权测试通道。每次任务独立传输，不使用面板或 B 站凭据。"""

import asyncio
import json
import math
import re
import stat
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

import httpx

_BASE = 'https://member.bilibili.com/x/bcut/rubick-interface'
_HOST = 'jssz-boss.biliapi.net'
_RESOURCE_HOST = 'jssz-boss.bilibili.co'
MAX_BYTES = 96 << 20
MAX_PART = 16 << 20
MAX_RESPONSE = 8 << 20
MAX_POLLS = 60
POLL_INTERVAL = 2
REQUEST_TIMEOUT = 20
TIMEOUT = 240


class OnlineFailure(RuntimeError):
    """Only internally generated stage names, numeric codes and fixed categories."""
    def __init__(self, stage, reason):
        super().__init__('在线语音转写失败')
        self.detail = f'{stage}：{reason}'


class OnlineRefused(OnlineFailure):
    """Explicit service refusal: don't send more audio in this batch."""


class OnlineTimeout(TimeoutError):
    def __init__(self, stage):
        super().__init__('在线语音转写超时')
        self.stage = stage


def _url(value: str, *, upload: bool = False) -> str:
    if not value.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in value):
        raise ValueError
    parts = urlsplit(value)
    # 上传节点与合并后交给识别 API 的资源地址不同；后者绝不作为 PUT 目标。
    hosts = (_HOST,) if upload else (_HOST, _RESOURCE_HOST)
    if parts.netloc not in hosts or not parts.path or '#' in value or '\\' in value:
        raise ValueError
    if parts.scheme == 'http' and (upload or parts.netloc == _RESOURCE_HOST):
        return 'https' + value[4:]
    if parts.scheme != 'https':
        raise ValueError
    return value


def _milliseconds(value):
    if isinstance(value, str) and re.fullmatch(r'[0-9]{1,9}(?:\.[0-9]{1,6})?', value.strip()):
        value = float(value)
    if type(value) not in (int, float) or not 0 <= value <= 86400000 or not math.isfinite(value):
        raise ValueError
    return value


def _segments(result) -> list[dict]:
    stage = '解析转写时间轴'
    if isinstance(result, str):
        if not result.strip():
            return []
        try:
            result = json.loads(result)
        except (ValueError, RecursionError):
            raise OnlineFailure(stage, '结果不是有效 JSON') from None
    if not isinstance(result, dict) or 'utterances' not in result:
        raise OnlineFailure(stage, '缺少分段列表')
    rows = result['utterances']
    if rows is None:
        return []
    if not isinstance(rows, list) or len(rows) > 50000:
        raise OnlineFailure(stage, '分段列表类型或数量异常')
    segments = []
    previous = 0
    for n, row in enumerate(rows, 1):
        if not isinstance(row, dict) or 'transcript' not in row:
            raise OnlineFailure(stage, f'第 {n} 段缺少文本字段')
        text = row['transcript']
        if text is None or (isinstance(text, str) and not text.strip()):
            continue  # 空白占位段不参与时间轴，不影响其他有效段
        if not isinstance(text, str):
            raise OnlineFailure(stage, f'第 {n} 段文本类型异常')
        try:
            start = _milliseconds(row.get('start_time'))
            end = _milliseconds(row.get('end_time'))
        except ValueError:
            raise OnlineFailure(stage, f'第 {n} 段时间戳缺失或格式异常') from None
        if not previous <= start < end:
            raise OnlineFailure(stage, f'第 {n} 段时间倒序或区间无效')
        previous = start
        segments.append({'start': start / 1000, 'end': end / 1000, 'text': text.strip()})
    if segments and isinstance(result.get('language'), str):
        segments[0]['language'] = result['language']
    return segments


async def transcribe(audio: Path, cancelled: Callable[[], bool], *,
                     transport: httpx.MockTransport | None = None,
                     authorized: Callable[[], bool] | None = None,
                     progress: Callable[[str], None] = lambda _: None) -> list[dict]:
    if cancelled():
        raise asyncio.CancelledError
    if type(transport) is httpx.MockTransport:
        return await _run(audio, cancelled, transport, progress)
    if transport is not None or not authorized or not authorized():
        raise RuntimeError('在线语音转写未开放')
    async with httpx.AsyncHTTPTransport(trust_env=False, retries=0) as network:
        return await _run(audio, lambda: cancelled() or not authorized(), network, progress)


async def _run(audio, cancelled, transport, progress):
    stage = '检查音频'
    def check():
        if cancelled():
            raise asyncio.CancelledError

    async def request(method, url, **kwargs):
        check()
        # 不创建客户端：不持有 Cookie、不跟随重定向、不记录带签名的 URL。
        req = httpx.Request(method, url, **kwargs)
        req.headers['User-Agent'] = 'Gaze-ASR-Compatibility-Test/1.0'
        async with asyncio.timeout(REQUEST_TIMEOUT):
            response = await transport.handle_async_request(req)
            try:
                check()
                if response.status_code in (403, 412, 429):
                    raise OnlineRefused(stage, f'HTTP {response.status_code}')
                if not response.is_success:
                    raise OnlineFailure(stage, f'HTTP {response.status_code}')
                if method == 'PUT':
                    etag = response.headers['etag'].strip('"')
                    if not etag or ',' in etag or '"' in etag:
                        raise ValueError
                    return etag
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    check()
                    if len(body) + len(chunk) > MAX_RESPONSE:
                        raise ValueError
                    body.extend(chunk)
                envelope = json.loads(body)
                code = envelope['code']
                if type(code) is not int or abs(code) > 99999999:
                    raise ValueError
                if code in (-352, -403, -412, 412, 429):
                    raise OnlineRefused(stage, f'服务代码 {code}')
                if code != 0:
                    raise OnlineFailure(stage, f'服务代码 {code}')
                return envelope['data']
            finally:
                await response.aclose()

    async def run():
        nonlocal stage
        check()
        info = audio.lstat()
        size = info.st_size
        if not stat.S_ISREG(info.st_mode) or not 0 < size <= MAX_BYTES:
            raise ValueError
        stage = '申请上传'
        progress(f'申请上传音频 · {size / 1048576:.2f} MiB')
        data = await request('POST', _BASE + '/resource/create', json={
            'type': 2, 'name': 'audio.m4a', 'size': size, 'ResourceFileType': 'm4a', 'model_id': '8',
        })
        stage = '校验分片参数'
        urls, part = data['upload_urls'], data['per_size']
        if (type(part) is not int or not 0 < part <= MAX_PART
                or type(data['size']) is not int or data['size'] != size
                or not isinstance(urls, list) or len(urls) != (size + part - 1) // part
                or len(urls) > 128):
            raise ValueError
        stage = '校验上传节点'
        urls = [_url(url, upload=True) for url in urls]
        stage = '校验资源标识'
        complete = {'InBossKey': data['in_boss_key'], 'ResourceId': data['resource_id'],
                    'UploadId': data['upload_id'], 'model_id': '8'}
        if not all(type(v) in (int, str) and v for v in complete.values()):
            raise ValueError
        etags = []
        with audio.open('rb') as source:
            for index, url in enumerate(urls):
                check()
                stage = f'上传分片 {index+1}/{len(urls)}'
                length = min(part, size - index * part)
                content = await asyncio.to_thread(source.read, length)
                if len(content) != length:
                    raise ValueError
                etags.append(await request('PUT', url, content=content,
                                           headers={'Content-Type': 'application/octet-stream'}))
                progress(f'音频上传 {index+1}/{len(urls)} 片 · {source.tell() * 100 // size}%')
            if source.read(1):
                raise ValueError
        complete['Etags'] = ','.join(etags)
        stage = '合并音频'
        resource = await request('POST', _BASE + '/resource/create/complete', json=complete)
        stage = '校验合并资源地址'
        resource_url = _url(resource['download_url'])
        progress('音频合并完成，正在创建识别任务')
        stage = '创建识别任务'
        task = await request('POST', _BASE + '/task', json={
            'resource': resource_url, 'model_id': '8',
        })
        task_id = task['task_id']
        if type(task_id) not in (int, str) or not task_id:
            raise ValueError
        stage = '查询识别结果'
        started = time.monotonic()
        last_report = started
        progress('在线识别任务已创建，等待结果')
        for attempt in range(MAX_POLLS):
            check()
            if attempt:
                await asyncio.sleep(POLL_INTERVAL)
            data = await request('GET', _BASE + '/task/result',
                                 params={'model_id': 7, 'task_id': task_id})
            state = data['state']
            if type(state) is int and state == 3:
                raise OnlineFailure(stage, '服务端识别失败')
            if type(state) is not int or state not in (0, 1, 2, 4):
                raise ValueError
            if state == 4:
                check()
                stage = '解析转写时间轴'
                return _segments(data['result'])
            now = time.monotonic()
            if now - last_report >= 10:
                progress(f'在线识别中 · 已等待 {int(now - started)} 秒')
                last_report = now
        raise TimeoutError

    try:
        async with asyncio.timeout(TIMEOUT):
            worker = asyncio.create_task(run())
            try:
                while not worker.done():
                    await asyncio.wait({worker}, timeout=0.25)
                    check()
                return worker.result()
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
    except OnlineFailure:
        raise
    except (TimeoutError, httpx.TimeoutException):
        raise OnlineTimeout(stage) from None
    except httpx.TransportError:
        raise OnlineFailure(stage, '网络或 TLS 连接异常') from None
    except OSError:
        raise OnlineFailure(stage, '读取音频或网络连接失败') from None
    except Exception:
        raise OnlineFailure(stage, '格式不符或未通过安全校验') from None
