"""Batch-scoped speech fallback, downstream of platform subtitle checks."""
from __future__ import annotations

import asyncio
import math
import threading
import time
from collections import Counter

from ..core.media import ProviderStop, TextEvidence
from ..providers.bilibili_audio import AudioError
from ..core.quality import language_code, min_chars, timeline_mismatch
from . import preferences, local, runtime

_slot = threading.Lock()


def checked(rows, duration, source, *, rejected=lambda _: None):
    if not rows:
        return rejected('正文为空')
    if len(rows) > 50000:
        return rejected('分段数超限')
    if reason := timeline_mismatch(rows, duration):
        return rejected(reason)
    parts, end, seconds = [], 0, 0
    for row in rows:
        start, stop, text = row.get('start'), row.get('end'), row.get('text')
        if (not isinstance(text, str) or type(start) not in (float, int) or type(stop) not in (float, int)
                or not math.isfinite(stop) or not 0 <= start < stop
                or (parts and start < parts[-1]['start'])):
            return rejected('分段格式或时间顺序异常')
        text = text.strip()
        if text:
            parts.append(dict(start=start, end=stop, text=text))
            seconds += max(0, stop - max(start, end))
            end = max(end, stop)
    words = [s['text'] for s in parts]
    if not words:
        return rejected('未返回有效语音分段')
    if len(words) >= 6 and max(Counter(words).values()) > len(words) / 2:
        return rejected(f'相同分段超过一半（共 {len(words)} 段）')
    text = ' '.join(words)
    minimum = min_chars(duration)
    if len(text) < minimum:
        return rejected(f'正文过短（{len(text)} 字，至少 {minimum} 字）')
    if len(text) > 500000:
        return rejected('正文超过 50 万字')
    if len({c for c in text.casefold() if c.isalnum()}) < 5:
        return rejected(f'正文高度重复（{len(text)} 字，不同有效字符不足 5 个）')
    return TextEvidence(source, text, parts, round(min(1, seconds / duration), 4),
                        language_code(rows[0].get('language')), '语音识别 · 按全片时长计算覆盖率', duration)


class SpeechBatch:
    def __init__(self, root, cancelled, log):
        self.root, self.cancelled, self.log = root, cancelled, log
        self.failures = 0
        self.refused = False
        self.attempted = set()

    async def obtain(self, media, duration, acquire, cached):
        if self.cancelled():
            raise asyncio.CancelledError
        opts = preferences.read(self.root)
        if not (opts.online or opts.local) or not 0 < duration <= 5400:
            return None
        if not opts.online and not await asyncio.to_thread(runtime.ready, self.root, opts.model):
            self.log('本地组件未准备，跳过转写', '转写', 'WARN')
            return None
        def stopped():
            return self.cancelled() or preferences.read(self.root) != opts
        while not _slot.acquire(False):
            if stopped():
                raise asyncio.CancelledError
            await asyncio.sleep(.2)
        try:
            if stopped():
                raise asyncio.CancelledError
            if media in self.attempted:
                return cached()
            online = opts.online and not self.refused and self.failures < 2 and runtime.audio_ready(self.root)
            cpu = opts.local and runtime.ready(self.root, opts.model)
            if not (online or cpu):
                self.log('转写组件未就绪或在线服务已暂停，沿用画面分析', '转写', 'WARN')
                return None
            self.attempted.add(media)
            def progress(message):
                self.log(message, '转写')

            def validate(rows, source, label, started):
                def rejected(reason):
                    self.log(f'{label}结果不可用：{reason}', '转写', 'WARN')
                result = checked(rows, duration, source, rejected=rejected)
                if result:
                    progress(f'{label}完成 · 100% · {len(result.segments)} 段 · {result.chars} 字 · '
                             f'耗时 {time.monotonic() - started:.1f} 秒')
                return result

            self.log('正在获取独立音轨', '音频')
            async with acquire(stopped) as audio:
                if stopped():
                    raise asyncio.CancelledError
                if online:
                    from . import bcut
                    progress('开始在线转写')
                    started = time.monotonic()
                    result = None
                    try:
                        rows = await bcut.transcribe(audio, stopped, progress=progress,
                            authorized=lambda: opts.online and opts.granted and preferences.read(self.root) == opts)
                        if stopped():
                            raise asyncio.CancelledError
                        # 正常返回但没有可用正文是材料问题，不应影响后续视频。
                        self.failures = 0
                        if rows:
                            result = validate(rows, 'asr-bcut', '在线转写', started)
                        else:
                            progress('在线识别完成，未返回有效语音分段')
                    except ProviderStop:
                        raise
                    except bcut.OnlineRefused as exc:
                        self.refused = True
                        self.log(f'在线转写失败 · {exc.detail}，本批暂停在线识别', '转写', 'WARN')
                    except bcut.OnlineFailure as exc:
                        self.failures += 1
                        self.log(f'在线转写失败 · {exc.detail}', '转写', 'WARN')
                    except bcut.OnlineTimeout as exc:
                        self.failures += 1
                        self.log(f'在线转写超时 · {exc.stage}', '转写', 'WARN')
                    except Exception:
                        self.failures += 1
                        self.log('在线转写失败 · 客户端或传输异常', '转写', 'WARN')
                    if stopped():
                        raise asyncio.CancelledError
                    if result:
                        return result
                    if self.failures >= 2:
                        progress('连续两次在线转写未成功，本批暂停在线识别')
                    progress('复用音轨，切换至本地 CPU 转写' if cpu else '未启用本地转写或模型未就绪，沿用已有材料')
                if cpu:
                    progress(f'开始本地 CPU 转写 · {opts.model} · 音频时长 {local.clock_label(duration)}')
                    started = time.monotonic()
                    try:
                        rows = await local.transcribe(audio, self.root / opts.model, stopped,
                                                      duration=duration, progress=progress)
                    except ProviderStop:
                        raise
                    except TimeoutError:
                        self.log('本地转写超时，沿用画面分析', '转写', 'WARN')
                        return None
                    except Exception:
                        self.log('本地转写失败 · 音频解码或模型推理异常', '转写', 'WARN')
                        return None
                    if stopped():
                        raise asyncio.CancelledError
                    return validate(rows, 'asr-local', '本地转写', started)
        except ProviderStop:
            raise
        except asyncio.CancelledError:
            raise
        except AudioError as exc:
            self.log(f'取音失败：{exc.detail}，沿用画面和已有材料', '音频', 'WARN')
        except Exception:
            self.log('取音或识别失败，沿用画面和已有材料', '转写', 'WARN')
        finally:
            _slot.release()
        return None
