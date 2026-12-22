"""Exercise the actual event handlers with a minimal offline DOM and fake HTTP."""
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(not shutil.which('node'), reason='Node required for panel events')
def test_speech_choices_and_polling():
    root = Path(__file__).resolve().parents[1]
    js = (root/'gaze/web/assets/ui.js').read_text(encoding='utf8')
    snippet = js[js.index('var speechSettings='):js.index('/* 启动 */')]
    html = (root/'gaze/web/ui.html').read_text(encoding='utf8')
    import json
    import re
    ids = re.findall(r'id="([^"]+)"', html)
    assert not {'speechSave', 'speechPolicy', 'speechOnlineState'}.intersection(ids)
    code = 'const ids='+json.dumps(ids)+';'+r'''
const assert=require('node:assert/strict'), nodes={}, http=[], timers=new Map();
for (const key of ids) nodes[key]={hidden:false,checked:false,disabled:false,
  showModal(){this.open=true}, close(){this.open=false}, querySelector(){return {}},
  click(){assert(!this.hidden && !this.disabled,key); this.onclick()}};
const $=key=>nodes[key], localStorage=new Map(), document={querySelector(){return null}};
localStorage.getItem=localStorage.get;localStorage.setItem=localStorage.set;
const setTimeout=fn=>{timers.set(fn,fn);return fn},clearTimeout=fn=>timers.delete(fn);
let state={admin:true,accepted:false,local:false,online:false,model:'tiny',version:'1.1',recipient:'bcut-test',online_available:true};
function saveSettings(){
  const body={};if(!speechSettings.attach(body)) return;
  assert(body.speech);http.push('./api/config');
  state={...state,...body.speech,recipient:'bcut-test',granted:!!body.speech.recipient};
  speechSettings.saved(state);speechSettings.unlock();
}
$('btnSave').onclick=saveSettings;
async function api(url,opts){
  http.push(url);const body=opts.body&&JSON.parse(opts.body);
  if(body){assert.equal(opts.method,'POST');if(url.endsWith('settings')){
    assert.equal(body.online,false);state={...state,...body};
  }else {assert.deepEqual(body,{});state.preparing=true;}}
  return {...state};
}
const tick=()=>new Promise(r=>setImmediate(r));
''' + snippet + r'''
(async()=>{
  await tick();assert($('speechDialog').open);assert($('speechAccept').disabled);
  $('speechLater').click();assert.equal(http.length,1);assert(!$('speechOnline').disabled);
  assert($('speechState').hidden);
  const box=$('speechLocal');box.checked=true;box.onchange();$('btnSave').click();
  assert($('speechDialog').open);assert.equal(http.length,1);
  $('speechAgree').checked=true;$('speechAgree').onchange();$('speechAccept').click();await tick();
  assert(state.local&&state.accepted);assert.equal(http.length,2);assert.equal(timers.size,0);
  $('speechPrepare').click();await tick();assert.equal(timers.size,1);
  state.ready=true;state.preparing=false;[...timers.values()][0]();await tick();
  assert.equal(timers.size,0);assert($('speechState').textContent.includes('就绪'));
  $('speechOnline').checked=true;$('speechOnline').onchange();$('btnSave').click();
  assert($('speechAccept').disabled);assert(!state.online);
  $('speechGrant').checked=true;$('speechGrant').onchange();$('speechAccept').click();
  assert(state.online&&state.local&&state.granted);assert.equal(http.at(-1),'./api/config');
  $('aboutPolicy').click();$('speechRevoke').click();await tick();
  assert(!state.local&&!state.accepted&&!box.checked);assert($('speechPrepare').hidden);
})().catch(e=>{console.error(e);process.exitCode=1});
'''
    subprocess.run(['node','-'], input=code.encode('utf8'), check=True, timeout=15)
