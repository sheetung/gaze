"""面板前端源码访问：拆分后 ui.html 只留骨架，样式与脚本在 assets/ 下。

测试大多需要「页面 + 样式 + 脚本」整体文本来做断言，这里统一拼接，
拆分前后测试写法不变。
"""
import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
WEB = ROOT / "gaze" / "web"
UI = (WEB / "ui.html").read_text(encoding="utf-8")
CSS = (WEB / "assets" / "ui.css").read_text(encoding="utf-8")
JS = (WEB / "assets" / "ui.js").read_text(encoding="utf-8")
PANEL = UI + "\n" + CSS + "\n" + JS


def panel_source(root=None) -> str:
    """返回面板前端的全部文本；传入的是仓库根或其 web 目录均可。"""
    base = pathlib.Path(root) if root is not None else WEB
    web = base / "gaze" / "web" if (base / "gaze").is_dir() else base / "web" if (base / "web").is_dir() else base
    parts = [(web / "ui.html").read_text(encoding="utf-8")]
    for name in ("ui.css", "ui.js"):
        path = web / "assets" / name
        if path.is_file():
            parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


def panel_root() -> pathlib.Path:
    """仓库根（旧测试里用来拼仓库内路径）。"""
    return ROOT
