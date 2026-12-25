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

VENDOR = ["httpx", "tzdata", "segno==1.6.6"]
# 带 C 扩展的依赖：fnOS 同时支持 x86_64 与 aarch64，必须按架构各装一份
BINARY_VENDOR = ["cryptography", "cffi", "pycparser", "pillow"]
WHEEL_PLATFORMS = {
    "arm64": "manylinux_2_28_aarch64",
    "x86_64": "manylinux_2_28_x86_64",
}
ARCH_DIR = APP / "lib-arch"



def strip_demo() -> None:
    """最后一道保险：发布包里绝不允许出现演示数据。"""
    demo = GAZE_DST / "demo.py"
    if demo.exists():
        demo.unlink()
        print("strip_demo: 已删除意外残留的 demo.py")
    else:
        print("strip_demo: 源码不含演示数据")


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


def vendor_binary_deps() -> None:
    """按目标架构各下一份二进制依赖到 app/lib-arch/<arch>。

    cryptography 依赖 cffi，两者都是编译产物：在 Windows 上装出来的 pyd 不能给
    Linux 用，所以这里用 pip download 明确指定目标平台，再解包到对应目录。
    运行期由 cmd/main 按 uname -m 选择目录，不需要用户额外装依赖。
    """
    import tempfile
    import zipfile

    if ARCH_DIR.exists():
        shutil.rmtree(ARCH_DIR)
    for key, platform_tag in WHEEL_PLATFORMS.items():
        target = ARCH_DIR / key
        target.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory() as tmp:
            # One package at a time with --no-deps: otherwise pip resolves against
            # the host interpreter (cp313/cp314 on CI) while targeting cp312/aarch64
            # and fails with a resolution conflict.
            for package in BINARY_VENDOR:
                cmd = [
                    sys.executable, "-m", "pip", "download", "--quiet",
                    "--only-binary=:all:", "--no-deps",
                    "--platform", platform_tag,
                    "--python-version", "3.12", "--implementation", "cp",
                    "--abi", "cp312", "--dest", tmp, package,
                ]
                subprocess.run(cmd, check=True)
            wheels = sorted(Path(tmp).glob("*.whl"))
            if not wheels:
                raise SystemExit(f"没有取到 {key} 架构的 wheel")
            for wheel in wheels:
                with zipfile.ZipFile(wheel) as zf:
                    for name in zf.namelist():
                        # 必须整包解压：cffi 的 _cffi_backend 是顶层模块，
                        # 只按包名过滤会把它漏掉，运行时报 ModuleNotFoundError
                        if not name.endswith("/") and "/licenses/" not in name:
                            zf.extract(name, target)
        size = sum(f.stat().st_size for f in target.rglob("*") if f.is_file())
        print(f"二进制依赖 -> {target.relative_to(REPO)}（{size / 1024 / 1024:.1f} MB）")


def prune_pillow() -> None:
    """只留下裁切 JPEG 雪碧图需要的 Pillow 部分。

    完整 Pillow 每架构约 20 MB，其中大半是 WebP/AVIF/FreeType/LCMS 等用不到的
    编解码库；观己只做「读 JPEG → 裁一格 → 存 JPEG」，删掉这些能省约 8 MB/架构。
    ``_imaging`` 实际动态链接的库（jpeg、tiff、openjp2、zstd、lzma、xcb）必须保留。
    """
    keep_libs = ("libjpeg", "libtiff", "libopenjp2", "libzstd", "liblzma", "libxcb", "libxau")
    drop_libs = ("libavif", "libharfbuzz", "libfreetype", "libwebp", "liblcms2",
                 "libpng", "libsharpyuv")
    drop_plugins = ("_imagingft", "_imagingtk", "_imagingcms", "_webp", "_avif", "_heif")
    removed = 0
    for arch_dir in sorted(ARCH_DIR.glob("*")):
        if not arch_dir.is_dir():
            continue
        libs = arch_dir / "pillow.libs"
        if libs.is_dir():
            for item in libs.iterdir():
                name = item.name.lower()
                if any(name.startswith(prefix) for prefix in drop_libs) and \
                        not any(name.startswith(prefix) for prefix in keep_libs):
                    item.unlink()
                    removed += 1
        pil = arch_dir / "PIL"
        if pil.is_dir():
            for item in pil.iterdir():
                stem = item.name.lower()
                if any(stem.startswith(prefix) for prefix in drop_plugins):
                    if item.is_dir():
                        shutil.rmtree(item, ignore_errors=True)
                    else:
                        item.unlink()
                    removed += 1
        size = sum(f.stat().st_size for f in arch_dir.rglob("*") if f.is_file())
        print(f"Pillow 精简 -> {arch_dir.relative_to(REPO)}（{size / 1024 / 1024:.1f} MB）")
    print(f"已移除 {removed} 个用不到的 Pillow 文件")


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
    vendor_binary_deps()
    prune_pillow()
    write_meta()
    sync_manifest_version(read_version())
    print("准备完成")
