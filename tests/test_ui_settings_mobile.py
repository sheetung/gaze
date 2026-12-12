"""设置页在窄屏不能被横向撑破。

之前 .set-tabs 是 inline-flex，5 个标签总宽 410px，在 390px 视口里把整页撑宽，
导致右侧内容被裁掉（手机上「关于」页整列看不到）。
"""

import pathlib
from ui_source import panel_source as _panel_source, panel_root as _panel_root

ROOT = pathlib.Path(__file__).resolve().parents[1]
UI = _panel_source()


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
    block = block[: len(block)]
    # 单列排布、卡片收窄、控件不溢出、长链接可折行
    assert ".f-row2{grid-template-columns:1fr" in block
    assert ".set-sec input,.set-sec select,.set-sec textarea{max-width:100%}" in block
    assert "overflow-wrap:anywhere" in block
    assert ".set-header{flex-direction:column" in block


def test_save_button_full_width_on_mobile():
    block = UI[UI.index("设置页：窄屏适配"):]
    block = block[: len(block)]
    assert ".set-savebar button{width:100%}" in block


def test_batch_modal_scrolls_only_its_fields():
    """整个弹窗不滚动，只有字段区内部滚动，操作栏永远可见。"""
    base = UI.index("生成弹窗：自适应无滚动版")
    block = UI[base:]
    body = block[block.index("#batchModal .body{"):]
    body = body[: body.index("}")]
    assert "display:flex" in body and "flex-direction:column" in body
    assert "overflow:hidden" in body and "max-height:94vh" in body

    fields = block[block.index("#batchModal .fields{"):]
    fields = fields[: fields.index("}")]
    assert "overflow-y:auto" in fields and "min-height:0" in fields

    actions = block[block.index("#batchModal .modal-actions{"):]
    actions = actions[: actions.index("}")]
    assert "flex:none" in actions, "操作栏不能参与压缩，否则会被裁掉"
    assert "border-top:1px solid var(--line-soft)" in actions


def test_batch_modal_has_small_viewport_rules():
    assert "@media (max-height:620px)" in UI
    assert "#batchModal .rp-day{height:26px;font-size:12px}" in UI
    assert "#batchModal .modal-actions button{flex:1}" in UI


def test_batch_modal_text_is_shortened():
    assert "batch-desc" in UI and "batch-tip" in UI
    assert UI.count("左闭右开：选 6→7 号只生成 6 号") == 1
    # 老的长文案不应复活
    assert "点一下选开始，点第二下选结束" not in UI
