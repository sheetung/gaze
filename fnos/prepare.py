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



def strip_demo() -> None:
    """发布包不携带演示数据：删除 demo.py 并移除对应 CLI 命令。"""
    import re as _re

    demo = GAZE_DST / "demo.py"
    if demo.exists():
        demo.unlink()
    cli = GAZE_DST / "cli.py"
    if not cli.exists():
        return
    text = cli.read_text(encoding="utf-8")
    text = text.replace("from .demo import build_demo_fixtures\n", "")
    start = text.find("\ndef _demo_target_has_real_data(")
    end = text.find("\nasync def _cmd_webhook_test(")
    if start != -1 and end != -1 and start < end:
        text = text[:start] + "\n" + text[end + 1:]
    text = text.replace(
        '    p_demo = sub.add_parser("demo", help="离线生成样例日报")\n'
        '    p_demo.add_argument("--out", help="输出数据目录")\n\n', "")
    text = text.replace(
        '        if args.command == "demo":\n'
        '            return asyncio.run(_cmd_demo(config, args.out))\n', "")
    text = _re.sub(r"^.*gaze demo.*\n", "", text, flags=_re.M)
    cli.write_text(text, encoding="utf-8")
    print("strip_demo: 已移除演示数据与 demo 命令")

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


def read_version() -> str:
    init = (REPO / "gaze" / "__init__.py").read_text(encoding="utf-8")
    for line in init.splitlines():
        if line.strip().startswith("__version__"):
            return line.split("=", 1)[1].strip().strip('"\'')
    raise SystemExit("读不到 gaze/__init__.py 的 __version__")


def sync_manifest_version(version: str) -> None:
    """把项目版本写进 fnOS manifest，避免两边版本号漂移。"""
    manifest = Path(__file__).resolve().parent / "fnos-app" / "manifest"
    lines = manifest.read_text(encoding="utf-8").splitlines()
    out, found = [], False
    for line in lines:
        if line.startswith("version="):
            out.append(f"version={version}")
            found = True
        else:
            out.append(line)
    if not found:
        out.insert(1, f"version={version}")
    manifest.write_text("\n".join(out) + "\n", encoding="utf-8")
    print(f"manifest version -> {version}")


def strip_docs() -> None:
    """保证 fnos-app 里没有文档，避免被打进 .fpk。"""
    app_dir = Path(__file__).resolve().parent / "fnos-app"
    removed = []
    for pattern in ("*.md", "*.markdown", "*.txt"):
        for f in app_dir.rglob(pattern):
            f.unlink()
            removed.append(str(f.relative_to(app_dir)))
    if removed:
        print("已移除 fnos-app 内的文档（不打进包）：", ", ".join(removed))
    else:
        print("fnos-app 内无文档，打包内容干净")
    return


def write_meta() -> None:
    version = read_version()
    (APP / "build-info.json").write_text(
        json.dumps({"gaze_version": version, "vendored": VENDOR},
                   ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    pyproject = (REPO / "pyproject.toml").read_text(encoding="utf-8")
    for line in pyproject.splitlines():
        if line.startswith("version"):
            pv = line.split("=", 1)[1].strip().strip('"\'')
            if pv != version:
                print(f"警告: pyproject.toml 版本 {pv} 与 gaze/__init__.py {version} 不一致")
            break
    print("gaze 版本:", version)


if __name__ == "__main__":
    APP.mkdir(parents=True, exist_ok=True)
    copy_source()
    strip_demo()
    strip_docs()
    install_deps()
    write_meta()
    sync_manifest_version(read_version())
    print("准备完成")
