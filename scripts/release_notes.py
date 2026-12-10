#!/usr/bin/env python3
"""取出当前版本的更新说明，供 Release 正文使用。

`fnos/fnos-app/manifest` 里的 `changelog=` 是「最新在前」的一行长文本，
形如 `0.3.25：…0.3.24：…`。这里返回第一条（当前版本）的正文。
"""

from __future__ import annotations

import pathlib
import re
import sys

MANIFEST = pathlib.Path("fnos/fnos-app/manifest")
VERSION_MARK = re.compile(r"(?=(?:\d+\.){2}\d+：)")

FALLBACK = "本次发布以内部调整为主，使用方式不变。"


def build_notes(manifest_path: pathlib.Path = MANIFEST) -> str:
    try:
        text = manifest_path.read_text(encoding="utf-8")
    except OSError:
        return FALLBACK

    line = next((l for l in text.splitlines() if l.startswith("changelog=")), "")
    raw = line[len("changelog="):].strip()
    if not raw:
        return FALLBACK

    # 以 "0.3.24：" 这类版本标记作为切分点，取第一段
    parts = [p.strip() for p in VERSION_MARK.split(raw) if p.strip()]
    if not parts:
        return raw
    first = parts[0]
    # 去掉开头的版本号和冒号
    first = re.sub(r"^(?:\d+\.){2}\d+：\s*", "", first)
    return first or FALLBACK


def main() -> int:
    sys.stdout.write(build_notes())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
