"""防回归测试：前端 saveSettings 必须覆盖所有设置区块。

这类 bug 很隐蔽（界面正常、点了保存、其他区块生效，唯独某块丢了），
用静态检查把它钉住。
"""
import pathlib
import re
from ui_source import panel_source as _panel_source, panel_root as _panel_root

UI = _panel_source()

# Only sections edited by the panel. File-only filters must not be resubmitted.
REQUIRED_SECTIONS = ["bilibili", "llm", "vision", "render", "web", "webhook", "schedule"]


def test_save_settings_submits_every_section():
    assert 'pref-tile' not in UI and 'showPreference(' not in UI
    html = UI
    start = html.index("function saveSettings")
    end = html.index("\n}", start)
    body = html[start:end]
    assert not re.search(r'\bdigest\s*:', body)

    for section in REQUIRED_SECTIONS:
        assert re.search(rf"\b{section}\s*:\s*\{{", body), (
            f"saveSettings 没有提交 {section} 区块——该区块的设置将无法保存"
        )


def test_save_settings_reads_known_inputs():
    """提交的对象里引用的元素 id 都必须真实存在。"""
    html = UI
    start = html.index("function saveSettings")
    end = html.index("\n}", start)
    body = html[start:end]

    ids = set(re.findall(r'\$\("([^"]+)"\)', body))
    declared = set(re.findall(r'id="([^"]+)"', html))
    missing = ids - declared
    assert not missing, f"saveSettings 引用了不存在的元素: {sorted(missing)}"


def test_ui_helper_functions_are_defined():
    """被调用的辅助函数必须有定义——删代码时容易漏掉，导致整页白屏。"""
    html = UI
    required = [
        "applyTheme", "syncHookFormatUI", "autoPickHookFormat",
        "renderModelList", "openModelPick", "pickModel",
        "setBusy", "renderDates", "currentDate",
        "rpRender", "rpPick", "rpOpen", "rpRange",
        "dpRender", "openDayPick",
    ]
    missing = [n for n in required if f"function {n}(" not in html]
    assert not missing, f"以下函数被调用但没有定义: {missing}"
