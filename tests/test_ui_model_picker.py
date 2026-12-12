"""模型下拉的三条交互约定，防止回归。

1. 手动点「扫描模型」只更新缓存与提示，不自动弹下拉；
2. 没有缓存时点开下拉，会自动扫描后再展示；
3. 下拉与展示框合并为一个点击区域：点输入框即展开，
   弹窗贴着输入框出现并夹在视口内。
"""

import pathlib
from ui_source import panel_source as _panel_source, panel_root as _panel_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = _panel_source()
HTML = UI


def test_manual_scan_does_not_open_the_popup():
    start = HTML.index('$("btnScanModels").addEventListener')
    body = HTML[start:HTML.index("});", start)]
    assert "openModelPick" not in body and "openModelPicker" not in body
    assert "scanModels()" in body


def test_opening_picker_without_cache_triggers_a_scan():
    start = HTML.index("function openModelPicker(")
    body = HTML[start:HTML.index("\n}", start)]
    assert "scanModels().then" in body
    assert "正在自动扫描" in body


def test_popup_is_positioned_against_the_field_and_clamped():
    start = HTML.index("function positionModelPop(")
    body = HTML[start:HTML.index("\n}", start)]
    assert 'closest(".modelwrap")' in body
    assert "window.innerWidth" in body and "window.innerHeight" in body


def test_single_click_target_with_visible_value():
    """输入框与下拉合并：没有独立 ▾ 按钮，整块可点，值直接可见。"""
    assert 'class="modelbtn"' not in HTML
    assert "document.querySelectorAll('.modelbtn')" not in HTML
    for field in ("itemModel", "digestModel", "visionModel"):
        assert f'data-pick="{field}"' in HTML
    # 三个模型框都是只读展示 + 点击展开
    assert HTML.count("readonly") >= 3
    assert 'closest(".modelwrap input[data-pick]")' in HTML
    # 不能再有 focus 自动展开（那会造成「闪一下就关」）
    assert 'el.addEventListener("focus", function () {\n    if ((S.models' not in HTML


def test_enter_accepts_a_hand_typed_model_id():
    assert "else if (typed) pickModel(typed)" in HTML
