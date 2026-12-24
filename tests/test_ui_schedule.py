"""设置 →「采样与日报」里的「定时自动生成」卡片：前端静态防回归。

后端契约（GET /api/state 的 config.schedule 与运行时 schedule 字段、POST /api/config
的 schedule 体）由后端测试覆盖；这里只钉前端接线，避免出现「卡片画出来了、点了保存
不生效」或「状态条永远空白」这类静默 bug。
"""
import re
from ui_source import panel_source as _panel_source

UI = _panel_source()

# 「采样与日报」tab 的容器片段：卡片必须落在其中
DIGEST_GROUP = 'data-sgroup="digest"'
NEXT_GROUP = 'data-sgroup="network"'

CARD_TITLE = "定时自动生成"
CARD_IDS = [
    "schedEnabled", "schedTime", "schedTarget", "schedDays",
    "schedCatchUp", "schedNotify", "schedStatus",
]
WEEKDAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
SCHEDULE_FIELDS = ["enabled", "time", "days", "target", "notify", "catch_up"]


def _digest_group() -> str:
    start = UI.index(DIGEST_GROUP)
    return UI[start:UI.index(NEXT_GROUP, start)]


def _function(name: str) -> str:
    """取函数体：到行首的右花括号为止（与其他 UI 测试的取法一致）。"""
    start = UI.index("function %s(" % name)
    return UI[start:UI.index("\n}", start)]


def _between(start_marker: str, end_marker: str) -> str:
    start = UI.index(start_marker)
    return UI[start:UI.index(end_marker, start)]


def _schedule_code() -> str:
    """本次新增的定时相关脚本：控件同步 → 状态渲染 → 星期胶囊点击。"""
    return _between("function syncScheduleControls(", "/* 面板重启后")


def test_card_lives_in_digest_group_after_sampling_card():
    group = _digest_group()
    assert 'id="prefSchedule"' in group and CARD_TITLE in group
    assert group.index("画面采样") < group.index(CARD_TITLE), "定时卡片应排在「画面采样」之后"
    # 沿用既有卡片结构，不自创视觉
    card = group[group.index('id="prefSchedule"'):]
    assert 'id="schedEnabled"' in card.split('</h2>',1)[0]
    assert '<div class="fields">' in card and '<div class="f">' in card
    assert '<div class="f-row2">' in card


def test_card_has_every_control_id():
    group = _digest_group()
    for element_id in CARD_IDS:
        assert 'id="%s"' % element_id in group, "缺少控件 #%s" % element_id

    assert '<input type="time" id="schedTime" value="08:00">' in group
    assert ('<label class="switch"><input type="checkbox" id="schedEnabled" aria-label="启用定时">'
            '<span class="track"></span></label>') in group
    assert '<input type="checkbox" id="schedCatchUp">' in group
    assert '<input type="checkbox" id="schedNotify">' in group
    assert "错过后补跑" in group and "生成后推送 Webhook" in group
    # 补跑语义要写清楚，不然用户不知道「补」的是什么
    assert "启动时若已过当天设定时间且目标日报还没生成，补跑一次" in group
    assert '<option value="yesterday">昨日（推荐）</option>' in group
    assert '<option value="today">今日</option>' in group
    # 状态条：role=status 让读屏软件能播报
    assert '<div class="hint" id="schedStatus" role="status"></div>' in group


def test_weekday_chips_are_multiselect():
    group = _digest_group()
    assert 'id="schedDays"' in group
    assert re.findall(r'data-day="([^"]+)"', group) == WEEKDAYS
    buttons = re.findall(
        r'<button type="button" class="fchip" data-day="([a-z]+)" aria-pressed="false">', group
    )
    assert buttons == WEEKDAYS, "每个星期都应是可多选的胶囊按钮"

    # 未启用时这些胶囊也不该被点到
    code = _schedule_code()
    assert 'b.classList.toggle("on",on)' in code
    assert 'b.setAttribute("aria-pressed",on?"true":"false")' in code
    assert 'if($("schedEnabled")&&!$("schedEnabled").checked) return;' in code


def test_save_settings_submits_schedule_payload():
    body = _function("saveSettings")
    assert re.search(r"\bschedule\s*:\s*\{", body), "saveSettings 没有提交 schedule，定时设置保存不了"

    block = body[body.index("schedule:{"):]
    block = block[:block.index("web:{")]
    for field in SCHEDULE_FIELDS:
        assert re.search(r"\b%s\s*:" % field, block), "schedule 少了字段 %s" % field
    assert '$("schedEnabled").checked' in block
    assert '$("schedTime").value||"08:00"' in block, "时间留空要回落到 08:00"
    assert "days:schedSelectedDays()" in block, "星期要取已选胶囊"
    assert '$("schedTarget").value' in block
    assert '$("schedNotify").checked' in block
    assert '$("schedCatchUp").checked' in block

    # 提交的 id 都得真实存在
    ids = set(re.findall(r'\$\("([^"]+)"\)', block))
    declared = set(re.findall(r'id="([^"]+)"', UI))
    assert not (ids - declared), "saveSettings 引用了不存在的元素: %s" % sorted(ids - declared)


def test_fill_settings_restores_schedule_controls():
    body = _between("function fillSettings(", "function saveSettings(")
    assert "c.schedule" in body, "fillSettings 没有读取 c.schedule"
    assert "var sc=c.schedule||{};" in body, "后端没给 schedule 时也要能渲染"
    assert '$("schedEnabled").checked=!!sc.enabled;' in body
    assert '$("schedTime").value=sc.time||"08:00";' in body
    assert '$("schedTarget").value=sc.target==="today"?"today":"yesterday";' in body
    assert "sc.days" in body and 'getAttribute("data-day")' in body
    assert 'b.classList.toggle("on",on)' in body, "回填后要恢复星期的选中态"
    assert 'b.setAttribute("aria-pressed",on?"true":"false")' in body
    assert '$("schedCatchUp").checked=sc.catch_up!==false;' in body
    assert '$("schedNotify").checked=sc.notify!==false;' in body
    assert "syncScheduleControls();" in body, "回填后要同步一次禁用状态"


def test_render_schedule_status_is_defined_and_wired():
    assert "function renderScheduleStatus(" in UI
    body = _function("renderScheduleStatus")
    assert "state.schedule" in body and '$("schedStatus")' in body

    load_state = _between("function loadState(", "function loadDigest(")
    assert "renderScheduleStatus(st);" in load_state, "loadState 成功后要渲染定时状态"

    poll_job = _between("function pollJob(", "function openTranscript(")
    assert "renderScheduleStatus(" in poll_job, "任务运行时下次运行时间会变，pollJob 也要刷新"

    # 渲染规则
    assert "未启用" in body
    assert "下次运行：" in body
    assert "上次运行：成功" in body
    assert "上次运行：跳过（已有任务或未满足条件）" in body
    assert "上次运行：失败" in body and "last_error" in body
    assert "idle" not in body, "idle 不应显示上次运行状态"

    # ISO 转本地显示，解析失败原样返回
    fmt = _function("fmtScheduleTime")
    assert "isNaN(d.getTime())" in fmt and "return raw;" in fmt
    assert "getFullYear()" in fmt and "getMinutes()" in fmt


def test_controls_are_disabled_while_schedule_is_off():
    sync = _function("syncScheduleControls")
    assert '$("schedEnabled")' in sync
    assert '"schedTime","schedTarget","schedCatchUp","schedNotify"' in sync
    assert "el.disabled=!enabled" in sync
    # 胶囊不是原生控件，用 pointer-events + opacity 表达禁用
    assert '$("schedDays")' in sync
    assert 'box.style.pointerEvents=enabled?"":"none"' in sync
    assert "box.style.opacity" in sync
    # 切开关即时生效
    assert '$("schedEnabled").addEventListener("change",syncScheduleControls)' in UI


def test_schedule_flow_never_uses_confirm_or_web_storage():
    code = _schedule_code()
    assert not re.search(r"(window\.confirm|localStorage|sessionStorage)", code)
    assert "window.confirm(" not in UI
    # 只存到后端配置里：不往浏览器本地塞东西
    assert "gaze-schedule" not in UI
