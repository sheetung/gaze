#!/usr/bin/env python3
"""一条命令产出飞牛 fnOS 应用包（默认签名）。

用法（在仓库根目录执行）：

    python fnos/release.py                       # 用默认证书路径，版本不变
    python fnos/release.py --bump patch          # 先把版本 +1（0.1.0 → 0.1.1）
    python fnos/release.py --key ~/developer.key --cert ~/developer.crt
    python fnos/release.py --nosign              # 仅本地调试包

默认会：
  1. 可选升版本（同时改 gaze/__init__.py 与 pyproject.toml）
  2. 运行 fnos/prepare.py（拷源码 + 装 httpx/tzdata 到 app/，并同步 manifest 版本）
  3. fnpack build 生成 com.gaze.fpk
  4. 校验包内 META-INF/signature.json 存在
  5. 打印体积与 SHA-256
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
FNOs_APP = REPO / "fnos" / "fnos-app"
MANIFEST = FNOs_APP / "manifest"


def bump_version(kind: str) -> str:
    init = REPO / "gaze" / "__init__.py"
    text = init.read_text(encoding="utf-8")
    m = re.search(r'__version__\s*=\s*"([^"]+)"', text)
    if not m:
        raise SystemExit("找不到 gaze/__init__.py 的 __version__")
    current = m.group(1)
    parts = [int(x) for x in re.findall(r"\d+", current)[:3]]
    while len(parts) < 3:
        parts.append(0)
    major, minor, patch = parts
    if kind == "major":
        major, minor, patch = major + 1, 0, 0
    elif kind == "minor":
        minor, patch = minor + 1, 0
    else:
        patch += 1
    new = f"{major}.{minor}.{patch}"
    init.write_text(text.replace(f'__version__ = "{current}"', f'__version__ = "{new}"'),
                    encoding="utf-8")

    pyproject = REPO / "pyproject.toml"
    pt = pyproject.read_text(encoding="utf-8")
    pyproject.write_text(pt.replace(f'version = "{current}"', f'version = "{new}"', 1),
                         encoding="utf-8")
    print(f"版本: {current} -> {new}")
    return new


def find_fnpack(explicit: str | None) -> str:
    if explicit:
        return explicit
    env = os.environ.get("FNPACK")
    if env and Path(env).exists():
        return env
    found = shutil.which("fnpack")
    if found:
        return found
    for cand in (REPO / ".tools" / "fnpack.exe", REPO / ".tools" / "fnpack",
                 Path(r".work\fnpack.exe"), Path(".work/fnpack")):
        if cand.exists():
            return str(cand)
    raise SystemExit("找不到 fnpack：请用 --fnpack 指定，或设置 FNPACK 环境变量")


def main() -> int:
    ap = argparse.ArgumentParser(description="打包飞牛 fnOS 应用")
    ap.add_argument("--key", default=os.environ.get("FN_APP_KEY_FILE",
                                                    str(Path.home() / "developer.key")))
    ap.add_argument("--cert", default=os.environ.get("FN_APP_CERT_FILE",
                                                     str(Path.home() / "developer.crt")))
    ap.add_argument("--fnpack", default=None, help="fnpack 可执行文件路径")
    ap.add_argument("--bump", choices=["none", "patch", "minor", "major"], default="none")
    ap.add_argument("--nosign", action="store_true", help="只出本地调试包")
    args = ap.parse_args()

    if args.bump != "none":
        bump_version(args.bump)

    # 1) 准备源码与依赖（同时同步 manifest 版本）
    subprocess.run([sys.executable, str(REPO / "fnos" / "prepare.py")], check=True,
                   cwd=str(REPO))

    # 2) 打包
    fnpack = find_fnpack(args.fnpack)
    cmd = [fnpack, "build", "--directory", str(FNOs_APP)]
    if args.nosign:
        cmd.insert(2, "--nosign")
    else:
        for flag, value in (("--key", args.key), ("--cert", args.cert)):
            if not Path(value).exists():
                raise SystemExit(f"证书文件不存在：{value}")
            cmd[2:2] = [flag, value]
    print("执行：", " ".join(cmd))
    subprocess.run(cmd, check=True, cwd=str(REPO))

    # 3) 校验产物
    # 取最新生成的那个：按名字排序在有历史包时会挑到旧版本
    fpks = sorted(REPO.glob("*.fpk"), key=lambda path: path.stat().st_mtime, reverse=True)
    if not fpks:
        raise SystemExit("没有找到生成的 .fpk")
    fpk = fpks[0]
    with tarfile.open(fpk, "r:gz") as tf:
        names = set(tf.getnames())
        manifest_text = tf.extractfile("manifest").read().decode("utf-8", "replace")

    print(f"\n产物 : {fpk.name}")
    print(f"体积 : {fpk.stat().st_size / 1024 / 1024:.2f} MB")
    print(f"SHA256: {hashlib.sha256(fpk.read_bytes()).hexdigest()}")
    version = re.search(r"^version\s*=\s*(\S+)", manifest_text, re.M)
    print(f"版本 : {version.group(1) if version else '?'}")
    if not args.nosign:
        if "META-INF/signature.json" in names and "META-INF/developer.crt" in names:
            print("签名 : 已签名 ✓")
        else:
            raise SystemExit("签名校验失败：包内缺少 META-INF/signature.json")
    else:
        print("签名 : 无（--nosign 仅用于本地调试）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
