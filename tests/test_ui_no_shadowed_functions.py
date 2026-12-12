"""前端全局函数名不能重复定义。

JavaScript 里后定义的函数会静默覆盖前面的，导致「东西明明渲染了却显示为空」。
日报「估算观看时长」空白就是 fmtDur 被趋势页的同名函数覆盖造成的：
Hero 期望 `{v, u}` 结构，覆盖后拿到的是字符串，取值全部变成 undefined。
"""

import pathlib
import re
from collections import Counter
from ui_source import panel_source as _panel_source, panel_root as _panel_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = _panel_source()
LOGIN = (ROOT / "gaze" / "web" / "login.html").read_text(encoding="utf-8")


def _script(text: str) -> str:
    blocks = re.findall(r"<script>(.*?)</script>", text, re.S)
    return "\n".join(blocks)


def _function_names(text: str) -> Counter:
    return Counter(re.findall(r"\bfunction\s+([A-Za-z_$][\w$]*)\s*\(", _script(text)))


def test_no_duplicate_function_definitions_in_panel():
    dupes = {name: n for name, n in _function_names(UI).items() if n > 1}
    assert not dupes, f"主面板存在重复定义的函数（后者会覆盖前者）：{dupes}"


def test_no_duplicate_function_definitions_in_login():
    dupes = {name: n for name, n in _function_names(LOGIN).items() if n > 1}
    assert not dupes, f"登录页存在重复定义的函数：{dupes}"


def test_hero_duration_formatter_is_unique_and_returns_parts():
    assert UI.count("function fmtDur(") == 1
    start = UI.index("function fmtDur(")
    body = UI[start: UI.index("\n}", start)]
    # Hero 需要 {v, u} 两部分，趋势页用 fmtDurText 返回字符串
    assert "return {v:" in body and "u:" in body
    assert UI.count("function fmtDurText(") == 1
    assert "fmtDurText(" in UI[UI.index("function fmtDurText("):]


def test_hero_stats_use_escaped_parts():
    assert "'<div class=\"v\">'+esc(it.v)+'<small>'+esc(it.u)+'</small></div>'" in UI
