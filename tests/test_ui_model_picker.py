"""模型下拉的三条交互约定，防止回归。

1. 手动点「扫描模型」只更新缓存与提示，不自动弹下拉；
2. 没有缓存时点开下拉，会自动扫描后再展示；
3. 弹窗按输入框定位（而不是按视口随便找个位置），并夹在视口内。
"""

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = ROOT / "gaze" / "web" / "ui.html"
HTML = UI.read_text(encoding="utf-8")


def _scan_handler_body() -> str:
    start = HTML.index('$("btnScanModels").addEventListener')
    end = HTML.index("});", start)
    return HTML[start:end]


def test_manual_scan_does_not_open_the_popup():
    body = _scan_handler_body()
    assert "openModelPick" not in body
    assert "openModelPicker" not in body
    assert "scanModels()" in body


def test_opening_picker_without_cache_triggers_a_scan():
    assert "function openModelPicker(" in HTML
    start = HTML.index("function openModelPicker(")
    end = HTML.index("\n}", start)
    body = HTML[start:end]
    assert "scanModels().then" in body
    assert "正在自动扫描" in body


def test_popup_is_positioned_against_the_field_and_clamped():
    assert "function positionModelPop(" in HTML
    start = HTML.index("function positionModelPop(")
    end = HTML.index("\n}", start)
    body = HTML[start:end]
    # 以输入框所在的行为锚点
    assert 'closest(".modelwrap")' in body
    # 不超出视口
    assert "window.innerWidth" in body and "window.innerHeight" in body
    assert "pop.style.left" in body and "pop.style.top" in body
    # 点击 ▾ 走自动扫描入口
    assert "openModelPicker(btn.dataset.for, btn)" in HTML
