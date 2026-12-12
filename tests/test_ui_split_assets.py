"""拆分 ui.html 后，前端资源仍要零构建、可缓存，并且能在飞牛子路径下加载。"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "gaze" / "web"
UI = (WEB / "ui.html").read_text(encoding="utf-8")
APP = (WEB / "app.py").read_text(encoding="utf-8")


def test_page_only_links_relative_stylesheet_and_script():
    assert '<link rel="stylesheet" href="./assets/ui.css">' in UI
    assert '<script src="./assets/ui.js" defer></script>' in UI
    assert "<style>" not in UI and "</style>" not in UI
    assert "<script>" not in UI


def test_stylesheet_and_script_files_exist_and_are_not_tiny():
    css = (WEB / "assets" / "ui.css").read_text(encoding="utf-8")
    js = (WEB / "assets" / "ui.js").read_text(encoding="utf-8")
    assert len(css) > 20_000 and len(js) > 50_000
    # 拆出来的是样式与脚本本体，不该包含 HTML 骨架
    assert "<!DOCTYPE" not in css and "<!DOCTYPE" not in js
    assert "<body" not in css and "</html>" not in js


def test_script_keeps_strict_mode_wrapper():
    js = (WEB / "assets" / "ui.js").read_text(encoding="utf-8")
    assert js.lstrip().startswith("(function(){")
    assert js.rstrip().endswith("})();")


def test_ui_html_is_now_a_readable_skeleton():
    assert UI.count("\n") < 800, "页面骨架仍过大，拆分不彻底"


def test_assets_are_served_with_cache_and_etag():
    assert "def _serve_public_asset" in APP
    assert "PUBLIC_ASSET_CACHE_SEC" in APP
    assert '"ETag"' in APP and "If-None-Match" in APP


def test_public_assets_are_reachable_before_login():
    # 登录页与首屏都需要样式/脚本：未登录时也要能取到 assets
    digest = (WEB / "routes_digest.py").read_text(encoding="utf-8")
    unauth = digest.index("if not _app._panel_authorized(self.headers):")
    assert "self._serve_public_asset(path)" in digest[:unauth]