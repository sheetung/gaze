"""设置页在窄屏不能被横向撑破。

之前 .set-tabs 是 inline-flex，5 个标签总宽 410px，在 390px 视口里把整页撑宽，
导致右侧内容被裁掉（手机上「关于」页整列看不到）。
"""

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = (ROOT / "gaze" / "web" / "ui.html").read_text(encoding="utf-8")


def test_tab_bar_cannot_stretch_the_page():
    rule = UI[UI.index(".set-tabs{"):]
    rule = rule[: rule.index("}")]
    assert "max-width:100%" in rule, "标签栏必须限制在容器内"
    assert "overflow-x:auto" in rule, "放不下时应横向滚动而不是撑破"
    assert "inline-flex" not in rule, "inline-flex 会按内容宽度撑开"


def test_tabs_do_not_shrink_or_wrap():
    rule = UI[UI.index(".set-tab{"):]
    rule = rule[: rule.index("}")]
    assert "flex:none" in rule and "white-space:nowrap" in rule


def test_mobile_settings_rules_exist():
    block = UI[UI.index("设置页：窄屏适配"):]
    block = block[: block.index("</style>")]
    # 单列排布、卡片收窄、控件不溢出、长链接可折行
    assert ".f-row2{grid-template-columns:1fr" in block
    assert ".set-sec input,.set-sec select,.set-sec textarea{max-width:100%}" in block
    assert "overflow-wrap:anywhere" in block
    assert ".set-header{flex-direction:column" in block


def test_save_button_full_width_on_mobile():
    block = UI[UI.index("设置页：窄屏适配"):]
    block = block[: block.index("</style>")]
    assert ".set-savebar button{width:100%}" in block


def test_batch_modal_is_compact_and_actions_stick():
    # 说明合并成短句，不再堆三行提示
    assert "batch-desc" in UI and "batch-tip" in UI
    assert UI.count("左闭右开：选 6→7 号只生成 6 号") == 1
    # 动作栏粘在底部，小屏也能点到开始/取消
    assert "modal-actions" in UI
    rule = UI[UI.index("#batchModal .modal-actions{"):]
    rule = rule[: rule.index("}")]
    assert "position:sticky" in rule and "bottom:0" in rule


def test_batch_modal_has_mobile_sizing_rules():
    block = UI[UI.index("生成弹窗：紧凑版"):]
    block = block[: block.index("</style>")]
    assert "#batchModal .body{max-height:92vh" in block
    assert "#batchModal .modal-actions button{flex:1}" in block
