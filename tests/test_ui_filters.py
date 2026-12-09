"""主题筛选标签必须真的可点：渲染出 data-fd/data-ft，且存在委托处理器。

这类控件最容易出现的回归是「标签渲染出来了，但没人监听点击」——
外观看着能点，实际点了没反应。这里用静态断言锁住三个关键点。
"""

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = ROOT / "gaze" / "web" / "ui.html"


def test_filter_section_is_rendered_by_its_own_function():
    html = UI.read_text(encoding="utf-8")
    assert "function itemsSectionHtml(" in html
    assert 'id="itemsSec"' in html


def test_filter_chips_carry_their_filter_values():
    html = UI.read_text(encoding="utf-8")
    assert '"fchip\'+(S.filter.domain?\'\':\' on\')+\'" data-fd=""' in html or 'data-fd=""' in html
    assert 'data-fd="\'+esc(k)+\'"' in html
    assert 'theme-chip" data-fd="\'+esc(it.domain)+\'"' in html
    assert 'theme-chip" data-ft="\'+esc(t)+\'"' in html


def test_click_handler_filters_in_place_without_scroll_jump():
    html = UI.read_text(encoding="utf-8")
    assert 'closest("[data-fd],[data-ft]")' in html, "缺少筛选标签的点击委托"
    assert "S.filter.domain = chip.getAttribute(\"data-fd\")" in html
    assert "S.filter.topic = chip.getAttribute(\"data-ft\")" in html
    # 只重绘列表块，而不是整页
    assert "sec.innerHTML = itemsSectionHtml(" in html
    # 以筛选栏为锚点恢复位置，避免跳回顶部
    assert "getBoundingClientRect().top" in html
    assert "window.scrollBy(0, delta)" in html


def test_generate_button_label_is_short():
    """顶栏按钮统一叫「生成」，不再出现「生成 / 批量…」。"""
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[1]
    ui = (root / "gaze" / "web" / "ui.html").read_text(encoding="utf-8")
    readme = (root / "README.md").read_text(encoding="utf-8")
    for text in (ui, readme):
        assert "生成 / 批量" not in text
        assert "批量…" not in text
    assert '<button id="btnBatch" class="primary"' in ui
