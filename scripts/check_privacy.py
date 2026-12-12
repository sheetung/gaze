#!/usr/bin/env python
"""推送前自检：确认没有个人数据会被提交。

检查三件事：
1. 敏感路径（config.toml / data / .work）没有被 git 跟踪；
2. 已跟踪的文本文件里没有 SESSDATA、API Key 之类的凭据；
3. 已跟踪的文本文件里没有真实 bvid（演示/测试数据用 ``BV1demo`` / ``BV1test`` 前缀，会被放行）。

用法：
    python scripts/check_privacy.py
退出码 0 表示通过，1 表示发现问题。
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# 这些路径一旦被跟踪就是配置泄漏
FORBIDDEN_TRACKED = {"config.toml"}

# 凭据形态
SECRET_PATTERNS = [
    (re.compile(r"SESSDATA=[A-Za-z0-9%]{16,}"), "SESSDATA 明文"),
    (re.compile(r"\bsk-[A-Za-z0-9]{16,}"), "API Key（sk- 前缀）"),
    (re.compile(r"\bghp_[A-Za-z0-9]{20,}"), "GitHub Token"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "AWS Access Key"),
]

# 真实 bvid 形态：BV1 + 9 位字母数字；测试/演示数据统一用 BV1demo / BV1test 前缀
BV_PATTERN = re.compile(r"\bBV1(?!demo|test)[0-9A-Za-z]{9}\b")

TEXT_SUFFIX = {".py", ".md", ".toml", ".html", ".txt", ".yml", ".yaml", ".json", ".cfg", ""}


def tracked_files() -> list[str]:
    try:
        out = subprocess.run(
            ["git", "ls-files"], cwd=ROOT, capture_output=True, text=True,
            encoding="utf-8", check=True,
        ).stdout
    except (subprocess.CalledProcessError, FileNotFoundError):
        print("× 不在 git 仓库中，或 git 不可用")
        sys.exit(1)
    return [line for line in out.splitlines() if line.strip()]


def main() -> int:
    problems: list[str] = []
    files = tracked_files()
    print(f"已跟踪文件：{len(files)}")

    for name in files:
        if name in FORBIDDEN_TRACKED:
            problems.append(f"[敏感文件被跟踪] {name}")
        if name.startswith("data/") or name.startswith(".work/"):
            problems.append(f"[本地数据被跟踪] {name}")

    for name in files:
        path = ROOT / name
        if path.suffix.lower() not in TEXT_SUFFIX:
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        for rx, label in SECRET_PATTERNS:
            m = rx.search(text)
            if m:
                problems.append(f"[{label}] {name}: …{m.group(0)[:24]}…")
        m = BV_PATTERN.search(text)
        if m:
            problems.append(f"[疑似真实 bvid] {name}: {m.group(0)}")

    if problems:
        print("\n发现 %d 个问题：" % len(problems))
        for item in problems:
            print("  ×", item)
        print("\n推送前请先处理，或把相关文件加入 .gitignore。")
        return 1

    print("✓ 通过：没有发现凭据、真实 bvid 或本地数据被跟踪。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
