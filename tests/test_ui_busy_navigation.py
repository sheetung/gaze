"""任务运行中，日期选择必须仍可用（生成入口才该禁用）。"""

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
JS = (ROOT / "gaze/web/assets/ui.js").read_text(encoding="utf-8")


def test_busy_state_only_locks_generation_entrypoints():
    start = JS.index("function setBusy(")
    body = JS[start:JS.index("\n}", start)]
    assert '"btnBatch","btnFetchThis"' in body
    assert '"dateBtn"' not in body.split("forEach")[0], "dateBtn 不应在禁用列表里"
    assert "dateBtn.disabled=false" in body
    assert "可切换查看其他日期" in body


def test_picking_a_day_does_not_depend_on_job_state():
    start = JS.index('$("dpGrid").addEventListener("click"')
    body = JS[start:JS.index("\n});", start)]
    assert "loadDigest(S.currentDate)" in body
    assert "running" not in body and "busy" not in body