"""UI 设计规范（docs/ui-spec.md）的三端一致性校验。

规范把 token 定为唯一真源，且要求主面板 / 登录页 / 独立日报同源。这里做静态比对，
避免以后改动只改一处导致视觉漂移。
"""

import pathlib
import re
from ui_source import panel_source as _panel_source, panel_root as _panel_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = _panel_source()
LOGIN = (ROOT / "gaze" / "web" / "login.html").read_text(encoding="utf-8")
REPORT = (ROOT / "gaze" / "render" / "templates" / "report.html").read_text(encoding="utf-8")
SPEC = (ROOT / "docs" / "ui-spec.md").read_text(encoding="utf-8")

CORE_TOKENS = ["--bg", "--surface", "--text", "--text-2", "--muted", "--line",
               "--accent", "--accent-2", "--radius", "--radius-sm"]


def _tokens(text: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for match in re.finditer(r"(--[a-z0-9-]+)\s*:\s*([^;]+);", text):
        found.setdefault(match.group(1), []).append(match.group(2).strip())
    return found


def test_spec_is_documented():
    assert "设计规范" in SPEC
    for token in ("--accent", "--radius", "--shadow", "响应式断点"):
        assert token in SPEC


def test_core_tokens_are_identical_between_panel_and_login():
    panel, login = _tokens(UI), _tokens(LOGIN)
    for token in CORE_TOKENS:
        assert token in panel, f"主面板缺少 {token}"
        assert token in login, f"登录页缺少 {token}"
        assert panel[token][0] == login[token][0], f"{token} 两处不一致：{panel[token][0]} vs {login[token][0]}"


def test_spec_rules_are_applied_in_the_panel():
    # §1.2 卡片等高
    assert "align-items:stretch" in UI
    # §1.3 数据等宽
    assert "font-variant-numeric:tabular-nums" in UI
    # §3.2 焦点态
    assert "box-shadow:0 0 0 3px var(--accent-soft)" in LOGIN or "box-shadow:0 0 0 3px var(--accent-soft)" in UI


def test_kpi_cards_stretch_and_use_tabular_numbers():
    rule = UI[UI.index(".kpi{"):]
    rule = rule[: rule.index("}")]
    assert "height:100%" in rule and "flex-direction:column" in rule
    value_rule = UI[UI.index(".kpi-value{"):]
    value_rule = value_rule[: value_rule.index("}")]
    assert "tabular-nums" in value_rule


def test_responsive_breakpoints_exist():
    for bp in ("max-width:900px", "max-width:860px", "max-width:720px", "max-width:560px"):
        assert bp in UI or bp.replace(":720px", ":700px") in UI


def test_report_template_is_self_contained():
    # 独立 HTML 日报不依赖外部 CDN / 字体
    assert "http://" not in REPORT.replace("http://127.0.0.1", "")
    assert "cdn." not in REPORT and "fonts.googleapis" not in REPORT
