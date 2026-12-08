"""把 gaze 源码与依赖打包进 fnOS 应用（原生 Python 运行，不用 Docker）。

用法：
    python fnos/prepare.py          # 生成 fnos/fnos-app/app/{gaze,lib}
    fnpack build --nosign --directory fnos/fnos-app

生成目录（已在 .gitignore 中忽略，避免源码重复提交）：
    fnos/fnos-app/app/gaze   ← gaze 包源码
    fnos/fnos-app/app/lib    ← httpx / tzdata 等纯 Python 依赖
"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
APP = Path(__file__).resolve().parent / "fnos-app" / "app"
LIB = APP / "lib"
GAZE_DST = APP / "gaze"

VENDOR = ["httpx", "tzdata"]


def copy_source() -> None:
    if GAZE_DST.exists():
        shutil.rmtree(GAZE_DST)
    shutil.copytree(
        REPO / "gaze",
        GAZE_DST,
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"),
    )
    print(f"源码 -> {GAZE_DST.relative_to(REPO)}")


def install_deps() -> None:
    if LIB.exists():
        shutil.rmtree(LIB)
    LIB.mkdir(parents=True, exist_ok=True)
    cmd = [sys.executable, "-m", "pip", "install", "--quiet", "--upgrade",
           "--target", str(LIB), *VENDOR]
    print("安装依赖：", " ".join(VENDOR))
    subprocess.run(cmd, check=True)
    count = sum(1 for _ in LIB.iterdir())
    print(f"依赖已落到 {LIB.relative_to(REPO)}（{count} 个条目）")


def write_meta() -> None:
    version = "0.0.0"
    init = (REPO / "gaze" / "__init__.py").read_text(encoding="utf-8")
    for line in init.splitlines():
        if line.startswith("__version__"):
            version = line.split("=", 1)[1].strip().strip('"\'')
            break
    (APP / "build-info.json").write_text(
        json.dumps({"gaze_version": version, "vendored": VENDOR},
                   ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print("gaze 版本:", version)


if __name__ == "__main__":
    APP.mkdir(parents=True, exist_ok=True)
    copy_source()
    install_deps()
    write_meta()
    print("准备完成")
