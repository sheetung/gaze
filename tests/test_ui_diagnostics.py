"""Run the log panel against deterministic pages without a live NAS or clipboard."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from ui_source import CSS, JS, UI


PANEL = UI[UI.index('<div id="view-logs"'):UI.index('<div id="view-settings"')]
SCRIPT = JS[JS.index('var logFilters='):JS.index('function refreshLogs()')]


def test_diagnostics_boundary():
    assert PANEL.index('id="llmUsageDetail"') < PANEL.index('id="logRun"')
    assert 'id="btnStopJob"' in PANEL
    assert 'row.textContent=e.text' in SCRIPT and 'innerHTML' not in SCRIPT
    assert 'j.logs' not in JS
    assert './api/logs/export?run=' in SCRIPT
    assert 'navigator.clipboard.writeText' in SCRIPT and 'execCommand("copy")' in SCRIPT


def test_log_interactions(tmp_path):
    if hasattr(os, 'geteuid') and os.geteuid() == 0:
        pytest.skip('Chromium sandbox requires a non-root user')
    chrome = next((shutil.which(name) for name in ('chromium', 'google-chrome', 'chrome', 'msedge')
                   if shutil.which(name)), None)
    if not chrome and os.name == 'nt':
        for root, suffix in [('ProgramFiles', 'Google/Chrome/Application/chrome.exe'),
                             ('ProgramFiles(x86)', 'Microsoft/Edge/Application/msedge.exe')]:
            path = Path(os.environ.get(root, '')) / suffix
            if path.is_file():
                chrome = str(path)
                break
    if not chrome:
        pytest.skip('Chromium not installed')
    page = tmp_path / 'logs.html'
    page.write_text('<!doctype html><meta charset="utf-8"><style>' + CSS + '</style>' +
                    PANEL.replace('style="display:none"', '') + '<script>' + MOCK + SCRIPT +
                    SCENARIO + '</script>', encoding='utf-8')
    result = subprocess.run([chrome, '--headless', '--disable-gpu', '--no-first-run',
                             '--disable-background-networking', f'--user-data-dir={tmp_path / "profile"}',
                             '--window-size=390,844', '--dump-dom', page.as_uri()],
                            capture_output=True, timeout=30, encoding='utf-8', errors='replace')
    assert result.returncode == 0, result.stderr
    assert '<body>passed</body>' in result.stdout, result.stdout[-800:]


MOCK = r'''
const $=id=>document.getElementById(id), fmtNum=String, job={running:true,log_revision:1};
let copied, download, deleted, message, delay, high=5;
const toast=t=>message=t;
Object.defineProperty(navigator,'clipboard',{value:undefined});
document.execCommand=cmd=>{copied=document.querySelector('textarea').value;return cmd==='copy';};
HTMLAnchorElement.prototype.click=function(){download=this.download;};
const runs=[{id:7,started:'2026-10-10 10:00:01',status:'running',source:'manual'},
            {id:3,started:'2026-10-09 10:00:01',status:'skipped',source:'scheduled'}];
async function api(path,opts){
  if(path==='./api/logs/export?run=3') return {text:'redacted export'};
  if(path==='./api/logs/clear'){deleted=opts;return {};}
  if(deleted) return {runs:[],run:null,entries:[],counts:{total:0,WARN:0,ERROR:0}};
  const q=new URL(path,location.href).searchParams, level=q.get('level');
  if(level==='ERROR') await new Promise(resolve=>delay=resolve);
  const run=q.get('run')==='latest'?runs[0]:runs.find(r=>String(r.id)===q.get('run'));
  const entries=Array.from({length:run.id===7?high:5},(_,i)=>({id:i+1,level:i%2?'WARN':'INFO',text:'<b>'+i+' '.repeat(10)+'x'.repeat(100)}))
    .filter(e=>(!level||e.level===level)&&(!q.has('before')||e.id<Number(q.get('before'))));
  return {runs,run,entries:entries.slice(-2),has_more:entries.length>2,counts:{total:5,WARN:2,ERROR:0},warning:'历史已截断'};
}
'''

SCENARIO = r'''
async function scenario(){
  const check=(ok,name)=>{if(!ok)throw Error(name);};
  const settle=async()=>{for(let i=0;i<12;i++)await Promise.resolve();};
  const box=$('logBox'), run=$('logRun');
  selectLog('latest','');await settle();
  check($('logClear').disabled&&run.options[1].text.includes('已跳过'),'status');
  check(!box.querySelector('b')&&$('logMessage').textContent==='历史已截断','safe text');
  for(const theme of ['light','dark']){
    document.documentElement.dataset.theme=theme;
    const wrap=$('logWrap');
    check(wrap.scrollWidth<=wrap.clientWidth&&box.scrollWidth<=box.clientWidth,'mobile overflow '+theme);
  }
  getSelection().selectAllChildren(box.firstChild);
  const selected=String(getSelection());
  high=11;job.log_revision++;syncLogRevision();await settle();
  check(box.children.length===8&&String(getSelection())===selected,'selection and multi-page update');
  getSelection().removeAllRanges();
  run.value='3';run.dispatchEvent(new Event('change'));await settle();
  $('logEarlier').click();await settle();
  job.log_revision++;syncLogRevision();await settle();
  check(run.value==='3'&&box.children.length===4&&!$('logEarlier').hidden,'preserve history');
  $('logEarlier').click();await settle();
  check(box.children.length===5&&$('logEarlier').hidden,'oldest');
  logFilters[2].click();logFilters[1].click();await settle();delay();await settle();
  check(box.querySelectorAll('[data-level=WARN]').length===2&&logFilters[1].querySelector('span').textContent==='2','filter race');
  $('logCopy').click();await settle();$('logDownload').click();await settle();
  check(copied==='redacted export'&&download==='gaze-log-3.txt','full export and HTTP fallback');
  job.running=false;runs[0].status='success';syncLogRevision();await settle();
  $('logClear').click();$('logClearCancel').click();check(!deleted,'cancel');
  $('logClear').click();$('logClearConfirm').click();await settle();
  check(deleted.method==='POST'&&deleted.body==='{}'&&$('logCopy').disabled&&box.querySelector('.log-empty'),'clear');
}
scenario().then(()=>document.body.textContent='passed').catch(e=>document.body.textContent=e.stack);
'''
