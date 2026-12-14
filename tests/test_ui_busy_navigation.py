"""任务运行中，日期选择必须仍可用（生成入口才该禁用）。"""

import pathlib

ROOT = pathlib.Path(__file__).resolve().parents[1]
JS = (ROOT / "gaze/web/assets/ui.js").read_text(encoding="utf-8")


def test_busy_state_only_locks_generation_entrypoints():
    start = JS.index("function setBusy(")
    body = JS[start:JS.index("\n}", start)]
    assert '$("btnFetchThis").disabled=running' in body
    assert '"dateBtn"' not in body
    assert 'top.disabled=log.disabled=stopping' in body
    assert 'running?"停止":"生成"' in body


def test_stop_confirmation_and_toolbar():
    html = (ROOT / "gaze/web/ui.html").read_text(encoding="utf-8")
    assert "jobBar" not in html + JS
    assert html.index('id="btnBatch"') < html.index('id="rawLink"') < html.index('id="btnTheme"')
    assert 'if(job.running) askStop(); else openBatch();' in JS
    assert '$("btnStopJob").addEventListener("click",askStop)' in JS
    assert '$("stopDialog").showModal()' in JS
    assert JS.count('./api/job/cancel') == 1
    assert JS.index('$("confirmStop").addEventListener') < JS.index('./api/job/cancel')


def test_picking_a_day_does_not_depend_on_job_state():
    start = JS.index('$("dpGrid").addEventListener("click"')
    body = JS[start:JS.index("\n});", start)]
    assert "loadDigest(S.currentDate)" in body
    assert "running" not in body and "busy" not in body
