"""滚动条三端统一：细、透明轨道、悬停加深、按下用主题色。"""

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
PANEL = (ROOT / "gaze" / "web" / "ui.html").read_text(encoding="utf-8")
LOGIN = (ROOT / "gaze" / "web" / "login.html").read_text(encoding="utf-8")
REPORT = (ROOT / "gaze" / "render" / "templates" / "report.html").read_text(encoding="utf-8")


def test_every_surface_has_exactly_one_scrollbar_block():
    for name, text in (("ui.html", PANEL), ("login.html", LOGIN), ("report.html", REPORT)):
        assert text.count("------ 滚动条 ------") == 1, f"{name} 滚动条块数量异常"
        assert text.count("::-webkit-scrollbar-thumb:active") == 1, name


def test_scrollbar_uses_design_tokens_only():
    for name, text in (("ui.html", PANEL), ("login.html", LOGIN), ("report.html", REPORT)):
        start = text.index("------ 滚动条 ------")
        # 块到下一个 CSS 注释为止；若后面没有注释，就截到 </style>
        nxt = text.find("/*", start)
        end = nxt if nxt != -1 else text.index("</style>", start)
        block = text[start:end]
        # 只依赖已有 token，不写死颜色
        assert "color-mix(in srgb,var(--text)" in block, name
        assert "var(--accent)" in block, name
        assert "scrollbar-width:thin" in block, name
        # 轨道透明，不出现实心背景
        assert "::-webkit-scrollbar-track{background:transparent}" in block, name
        # 不应出现十六进制色值（说明没写死）
        assert "#" not in block.replace("#{", ""), f"{name} 滚动条写死了颜色"


def test_report_template_still_self_contained_after_change():
    assert "fonts.googleapis" not in REPORT
    assert "cdn." not in REPORT
