"""滚动条三端统一：细、透明轨道、悬停加深、按下用主题色。

颜色走 --sb-thumb / --sb-thumb-hover 两个 token：深色模式必须是"深底浅条"，
不能只靠 --text 的透明度（那样深色下几乎看不见，还会被滚动槽的白边衬出来）。
"""

import pathlib
import re
from ui_source import panel_source as _panel_source, panel_root as _panel_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
PANEL = _panel_source()
LOGIN = (ROOT / "gaze" / "web" / "login.html").read_text(encoding="utf-8")
REPORT = (ROOT / "gaze" / "render" / "templates" / "report.html").read_text(encoding="utf-8")
SURFACES = (("ui.html", PANEL), ("login.html", LOGIN), ("report.html", REPORT))


def _rule(text: str, selector: str) -> str:
    """取某条 CSS 规则的规则体（简单花括号匹配，够用）。"""
    i = text.index(selector)
    j = text.index("{", i) + 1
    depth = 1
    k = j
    while k < len(text) and depth:
        if text[k] == "{":
            depth += 1
        elif text[k] == "}":
            depth -= 1
        k += 1
    return text[j:k - 1]


def test_every_surface_has_exactly_one_scrollbar_block():
    for name, text in SURFACES:
        assert text.count("------ 滚动条 ------") == 1, name
        assert text.count("::-webkit-scrollbar-thumb:active") == 1, name


def test_thumb_colors_come_from_theme_tokens():
    for name, text in SURFACES:
        assert text.count("--sb-thumb:") == 2, f"{name} 明暗两套都要定义"
        assert text.count("--sb-thumb-hover:") == 2, name
        assert "background:var(--sb-thumb);" in text, name
        body = _rule(text, "::-webkit-scrollbar-thumb{")
        assert "var(--sb-thumb)" in body, name
        # 不许再写死 rgba/hex 颜色
        assert "#" not in body and "rgba(" not in body, f"{name} 滚动条写死了颜色"


def test_scrollbar_is_thin_with_transparent_track():
    for name, text in SURFACES:
        assert "scrollbar-width:thin" in text, name
        assert "scrollbar-color:var(--sb-thumb) transparent" in text, name
        assert "::-webkit-scrollbar-track{background:transparent}" in text, name


def test_dark_theme_uses_a_light_thumb():
    for name, text in SURFACES:
        # 深色根必须「深底浅条」：--sb-thumb 要用浅色系（白色系高亮），且来自 token。
        # 面板/登录页用 data-theme，导出日报用 prefers-color-scheme。
        for sel in ('html[data-theme="dark"]', "@media (prefers-color-scheme: dark)"):
            if sel in text:
                dark_block = text[text.index(sel):]
                dark_block = dark_block[: dark_block.index("}")]
                break
        else:
            raise AssertionError(f"{name} 找不到深色定义")
        m = re.search(r"--sb-thumb:\s*([^;]+);", dark_block)
        assert m, f"{name} 深色缺少 --sb-thumb token"
        val = m.group(1).strip()
        assert "255,255,255" in val or "241,245,249" in val, \
            f"{name} 深色滚动条应为浅色 token（白色系高亮），实际 {val}"


def test_html_has_background_to_avoid_white_gutter():
    for name, text in SURFACES:
        assert "scrollbar-gutter:stable;background:var(--bg)" in text, name


def test_report_template_still_self_contained_after_change():
    assert "fonts.googleapis" not in REPORT
    assert "cdn." not in REPORT
