"""深色模式滚动条、主题图标动画、自定义区间浮层随滚动关闭。"""

import pathlib
import re
from ui_source import panel_source as _panel_source, panel_root as _panel_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = _panel_source()


def test_scrollbar_colors_are_per_theme_tokens():
    # 明暗两套各自定义，不能再靠 --text 的透明度糊过去
    assert UI.count("--sb-thumb:") == 2
    assert UI.count("--sb-thumb-hover:") == 2
    assert "scrollbar-color:var(--sb-thumb) transparent" in UI
    assert "background:var(--sb-thumb)" in UI
    assert "background:var(--sb-thumb-hover)" in UI
    # 浅色模式用深色条，深色模式用浅色条；两种颜色都来自 --sb-thumb token
    assert "--sb-thumb:rgba(17,17,19,.20)" in UI
    assert "--sb-thumb:rgba(255,255,255,.22)" in UI


def test_html_has_a_background_to_avoid_white_scrollbar_gutter():
    assert "scrollbar-gutter:stable;background:var(--bg)" in UI


def test_theme_button_has_two_icons_and_swaps_by_theme():
    assert 'class="ico ico-moon"' in UI
    assert 'class="ico ico-sun"' in UI
    # 默认（浅色）显示月亮，深色显示太阳
    assert '.theme-btn .ico-sun{opacity:0' in UI
    assert 'html[data-theme="dark"] .theme-btn .ico-moon{opacity:0' in UI
    assert 'html[data-theme="dark"] .theme-btn .ico-sun{opacity:1' in UI
    # 有动画，不是瞬间切换
    assert "transition:transform .38s" in UI


def test_stat_range_popover_closes_on_scroll_and_resize():
    block = UI[UI.index("bindStatRange"):]
    block = block[: block.index("})();")]
    assert 'window.addEventListener("scroll", close' in block
    assert 'window.addEventListener("resize", close)' in block
    assert "capture: true" in block, "要能捕捉内层容器的滚动"


def test_stat_range_popover_still_ignores_inside_clicks():
    block = UI[UI.index("bindStatRange"):]
    block = block[: block.index("})();")]
    assert 'pop.addEventListener("click", function (e) { e.stopPropagation(); });' in block
    assert 'document.addEventListener("click"' in block


def test_theme_toggle_does_not_trap_dark_os_users():
    """在系统深色模式下，首次点击主题按钮应能正常切到 dark。"""
    idx = UI.index('$("btnTheme").addEventListener("click"')
    snippet = UI[idx:idx + 300]
    assert 'getAttribute("data-theme")==="dark"' in snippet
    assert "sysDark" not in snippet

