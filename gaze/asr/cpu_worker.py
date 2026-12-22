"""本机 CPU 识别。stdout 先发送 @整数秒 换行帧，最后发送完整 JSON 数组。"""

import json
import math
import os
import sys
from collections.abc import Iterator
from contextlib import suppress
from pathlib import Path

from .local import MAX_OUTPUT

RATE = 16000
WINDOW = 180
OVERLAP = 3


def _pcm(audio: Path) -> Iterator[bytes]:
    import av

    # 限定为本地 M4A 文件对象，不将路径当作 URL 或播放列表解析。
    with audio.open('rb') as source, av.open(source, format='mov') as media:
        resampler = av.AudioResampler(format='flt', layout='mono', rate=RATE)
        for frame in media.decode(audio=0):
            frame.pts = None
            for out in resampler.resample(frame):
                yield out.to_ndarray().tobytes()
        for out in resampler.resample(None):
            yield out.to_ndarray().tobytes()


def _windows(audio: Path) -> Iterator[tuple[int, bytes]]:
    size = WINDOW * RATE * 4  # float32，单声道
    step = (WINDOW - OVERLAP) * RATE * 4
    buf = bytearray()
    offset = 0
    for block in _pcm(audio):
        buf.extend(block)
        while len(buf) >= size:
            yield offset, bytes(memoryview(buf)[:size])
            del buf[:step]
            offset += WINDOW - OVERLAP
    if buf and (not offset or len(buf) > size - step):
        yield offset, bytes(buf)


def _segments(audio: Path, model_dir: Path, report=lambda _: None) -> Iterator[dict]:
    import numpy as np
    from faster_whisper import WhisperModel

    # 缺少 tokenizer 时部分版本会回退到在线词表，必须拒绝。
    if not (model_dir / 'tokenizer.json').is_file():
        raise ValueError
    model = WhisperModel(str(model_dir), device='cpu', compute_type='int8',
                         cpu_threads=2, num_workers=1, local_files_only=True)
    last_end, last_text = 0.0, ''
    language = None
    for offset, pcm in _windows(audio):
        samples = np.frombuffer(pcm, dtype=np.float32)
        segments, info = model.transcribe(samples, language=language, beam_size=1, temperature=0,
                                          condition_on_previous_text=False)
        duration = len(samples) / RATE
        seam = offset and last_end > offset
        for segment in segments:
            start, end = float(segment.start), float(segment.end)
            if not math.isfinite(start) or not math.isfinite(end) or not 0 <= start < end:
                continue
            text = segment.text.strip()
            if seam and start < OVERLAP:
                # 窗口接缝处可能重复整句，也可能把上句尾部并入新句。
                for n in range(min(len(last_text), len(text), 128), 1, -1):
                    if last_text.endswith(text[:n]):
                        text = text[n:].strip()
                        break
            start = max(last_end, offset + start)
            end = offset + min(end, duration)
            report(int(end))
            if text and end > start:
                seam = False
                row = {'start': start, 'end': end, 'text': text}
                if not language:
                    language = getattr(info, 'language', None)
                    if language:
                        row['language'] = language
                yield row
                last_end, last_text = end, text
        # 包含无声区的窗口也已经被完整处理；offset 排除了重叠的 3 秒。
        report(int(offset + duration))


def main() -> int:
    if hasattr(os, 'nice'):
        with suppress(OSError):
            os.nice(10)
    try:
        sent = 0

        def report(seconds):
            nonlocal sent
            if seconds >= sent + 5:
                sys.stdout.buffer.write(f'@{seconds}\n'.encode('ascii'))
                sys.stdout.buffer.flush()
                sent = seconds

        data = bytearray(b'[')
        for row in _segments(Path(sys.argv[1]), Path(sys.argv[2]), report):
            if len(data) > 1:
                data.extend(b',')
            data.extend(json.dumps(row, ensure_ascii=False).encode('utf-8'))
            if len(data) >= MAX_OUTPUT:
                raise ValueError
        data.extend(b']')
        sys.stdout.buffer.write(data)
        return 0
    except Exception:
        return 1


if __name__ == '__main__':
    sys.exit(main())
