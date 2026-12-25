"""Offline interaction tests for the account card; no real credentials, QR or transport."""
from pathlib import Path
import json
import re
import shutil
import subprocess

import pytest


WEB = Path(__file__).resolve().parents[1] / 'gaze/web'
pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='Node required for account interaction tests')


def panel(scenario):
    js = (WEB / 'assets/ui.js').read_text(encoding='utf8')
    html = (WEB / 'ui.html').read_text(encoding='utf8')
    ids = re.findall('id="([^"]+)"', html)
    snippet = js[js.index('var accountPanel='):js.index('var speechSettings=')]
    assert all(ids.count(key) == 1 for key in re.findall(r"\$\('([^']+)'\)", snippet))
    assert not re.search(r'(innerHTML|localStorage|sessionStorage|console\.)', snippet)
    code = 'const ids='+json.dumps(ids)+';'+r'''
const assert=require('node:assert/strict');
const S={view:'settings'}, requests=[], timers=new Map();
let now=0, basic=true;
Date.now=()=>now;
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const setTimeout=(fn,delay)=>{timers.set(fn,now+delay);return fn};
const clearTimeout=fn=>timers.delete(fn);
async function advance(ms){now+=ms;for(const [fn,due] of [...timers])if(due<=now&&timers.delete(fn))fn();await tick()}
class Element extends EventTarget {
 constructor(){super();this.hidden=this.disabled=this.open=false;this.textContent=this.value=''}
 click(){if(!this.hidden&&!this.disabled)this.onclick?.()}
 close(){this.open=false;this.dispatchEvent(new Event('close'))}
 showModal(){assert(!this.open);this.open=true}
 removeAttribute(key){delete this[key]}
 focus(){}
 getBoundingClientRect(){return {left:10,right:320,top:10,bottom:400}}
}
const document=new Element(),window=new Element();document.querySelector=()=>basic?{}:null;
const nodes=Object.fromEntries(ids.map(key=>[key,new Element()]));const $=id=>nodes[id];
const dialog=$('accountDialog'), confirm=$('accountConfirm'), qr=$('accountCode'), input=$('accountUidInput');
function fetch(url,opts){return new Promise(resolve=>requests.push({url,opts,respond(data){resolve({ok:data.ok!==false,json:async()=>data})}}))}
function take(route,body){
 const req=requests.shift();assert.equal(req?.url,'./api/account/'+route);
 assert.equal(req.opts.cache,'no-store');assert.equal(req.opts.redirect,'error');
 if(route!=='status'){assert.equal(req.opts.method,'POST');assert.deepEqual(JSON.parse(req.opts.body),body)}
 return req;
}
const status={ok:true,owner_uid:'',admin:true,managed:false,configured:false,qr_available:true,legacy:false};
const waiting={ok:true,state:'waiting',token:'one',qr_svg:'Zml4dHVyZQ==',expires_in:35};
const candidate={ok:true,state:'confirm',uid:'42',name:'<img onerror=notMarkup>',expires_in:35};
async function enter(overrides={}){basic=true;accountPanel.navigate();take('status').respond({...status,...overrides});await tick()}
function vis(hidden){document.hidden=hidden;document.dispatchEvent(new Event('visibilitychange'))}
function cancel(){const req=take('cancel',{token:'one'});assert(req.opts.keepalive);req.respond({ok:true})}
'''
    code += js[js.index('function api(path,opts)'):js.index('\n}',js.index('function api(path,opts)'))+2]+'\n'+snippet
    code += '\n(async()=>{\n'+scenario+r'''
await tick();assert(!requests.length&&timers.size===0&&!dialog.open);
})().catch(error=>{console.error(error);process.exitCode=1});
'''
    subprocess.run(['node','-'], input=code, encoding='utf8', check=True, timeout=15)


def test_qr_visibility_single_poll_explicit_identity_confirmation():
    panel(r'''
await enter();$('apiKey').value='other-draft';$('sessdata').value='manual-draft';
$('accountQr').click();$('accountQr').click();take('start',{method:'qr'}).respond(waiting);await tick();
assert(dialog.open&&!qr.hidden&&qr.src==='data:image/svg+xml;base64,'+waiting.qr_svg);
await advance(2999);assert(!requests.length);vis(true);await advance(6000);assert(!requests.length);
vis(false);vis(false);await advance(0);const req=take('poll',{token:'one'});
vis(true);vis(false);await advance(5000);assert(!requests.length);
req.respond({ok:true,state:'scanned'});await tick();assert(qr.hidden&&!qr.src);
await advance(3000);assert(!requests.length);await advance(200);
take('poll',{token:'one'}).respond(candidate);await tick();
assert.equal($('accountName').textContent,candidate.name);assert.equal($('accountUid').textContent,'42');
assert.equal(input.value,'');assert(!confirm.disabled&&$('accountProof').hidden&&!requests.length);
assert.equal(confirm.textContent,'确认绑定');confirm.click();confirm.click();$('accountCancel').click();assert(dialog.open);
take('confirm',{token:'one',uid:'42'}).respond({ok:true});await tick();
take('status').respond({...status,configured:true,owner_uid:'42'});await tick();
assert.equal($('apiKey').value,'other-draft');assert.equal($('sessdata').value,'manual-draft');
assert.equal(input.value,'');assert.equal($('accountUid').textContent,'');assert(!$('accountCurrent').hidden);
''')


def test_unprivileged_managed_mismatch_and_logout():
    panel(r'''
await enter({admin:false,configured:true,owner_uid:'42'});
assert($('accountQr').hidden&&$('accountCurrent').hidden&&$('accountLogout').hidden&&$('accountManual').hidden);
assert(!$('accountNote').textContent.includes('42'));$('accountCheck').onclick();assert(!requests.length);
await enter({managed:true,configured:true,owner_uid:'17'});
$('accountQr').onclick();$('accountLogout').onclick();assert(!requests.length);
$('accountCurrent').click();take('start',{method:'current'}).respond({...candidate,token:'one'});await tick();
cancel();assert(!dialog.open&&$('accountMessage').textContent.includes('不一致'));
await enter({configured:true,owner_uid:'42',qr_available:false});assert($('accountQr').hidden&&!$('accountManual').hidden);
$('accountCurrent').click();take('start',{method:'current'}).respond({...candidate,token:'one'});await tick();
assert($('accountProof').hidden&&!confirm.disabled);$('accountCancel').click();cancel();
$('accountLogout').click();assert(!requests.length);$('accountCancel').click();assert(!requests.length);
$('accountLogout').click();confirm.click();take('logout',{}).respond({ok:true});await tick();
take('status').respond({...status,owner_uid:'42'});await tick();assert($('accountLogout').hidden);
''')


def test_verified_old_session_requires_confirmation_but_not_retyping():
    panel(r'''
await enter({legacy:true,configured:true});
$('accountCurrent').click();take('start',{method:'current'}).respond({...candidate,legacy:true,require_uid:false,token:'one'});await tick();
assert($('accountProof').hidden&&!confirm.disabled&&$('accountUid').textContent==='42');
assert(!requests.length&&confirm.textContent==='确认绑定');
confirm.click();take('confirm',{token:'one',uid:'42'}).respond({ok:true});await tick();
take('status').respond({...status,configured:true,owner_uid:'42'});await tick();
assert.equal($('accountCurrent').textContent,'检查登录状态');
''')


def test_manual_legacy_and_failed_identity_check():
    panel(r'''
await enter({legacy:true});$('accountCheck').click();assert(!requests.length);
$('sessdata').value='offline';$('bilijct').value='test';$('accountCheck').click();
const data={method:'manual',sessdata:'offline',bili_jct:'test'};
take('start',data).respond({ok:false,error:'offline'});await tick();
assert(!dialog.open&&!$('accountMessage').textContent.includes('offline'));assert.equal($('sessdata').value,'offline');
$('accountCheck').click();take('start',data).respond({...candidate,legacy:true,token:'one'});await tick();
assert(confirm.disabled&&!input.value&&$('accountFeedback').textContent.includes('原账号'));
assert(!$('accountUid').textContent.includes('42'));
input.value='43';input.oninput();confirm.click();assert(!requests.length&&confirm.disabled);
input.value='42';input.oninput();confirm.click();take('confirm',{token:'one',uid:'42'}).respond({ok:true});await tick();
take('status').respond({...status,configured:true,owner_uid:'42'});await tick();
assert(!$('sessdata').value&&!$('bilijct').value);
''')


def test_hidden_timeout_navigation_and_late_responses():
    panel(r'''
await enter();$('accountQr').click();const start=take('start',{method:'qr'});basic=false;accountPanel.navigate();
start.respond(waiting);await tick();cancel();assert(!dialog.open&&!qr.src);
await enter();$('accountQr').click();take('start',{method:'qr'}).respond(waiting);await tick();
await advance(3200);const poll=take('poll',{token:'one'});dialog.dispatchEvent(new Event('cancel',{cancelable:true}));cancel();
poll.respond(candidate);await tick();assert(!dialog.open&&!qr.src&&!$('accountUid').textContent);
$('accountQr').click();take('start',{method:'qr'}).respond(waiting);await tick();vis(true);await advance(36000);cancel();
assert(!dialog.open&&$('accountMessage').textContent.includes('过期'));vis(false);await advance(40000);
$('accountQr').click();take('start',{method:'qr'}).respond(waiting);await tick();
window.dispatchEvent(new Event('pagehide'));cancel();assert(!qr.src&&!dialog.open);
''')


def test_failed_poll_stops_and_scrubs_backend_error():
    panel(r'''
await enter();$('accountQr').click();take('start',{method:'qr'}).respond(waiting);await tick();
await advance(3200);take('poll',{token:'one'}).respond({ok:false,error:'触发风控 fixture'});await tick();
cancel();assert(!dialog.open&&!qr.src);assert.match($('accountMessage').textContent,/限制访问/);
assert(!$('accountMessage').textContent.includes('fixture'));await advance(60000);
$('accountQr').click();take('start',{method:'qr'}).respond(waiting);await tick();
await advance(3200);take('poll',{token:'one'}).respond(candidate);await tick();
input.value='42';input.oninput();confirm.click();take('confirm',{token:'one',uid:'42'}).respond({ok:false,error:'已过期'});await tick();
cancel();take('status').respond(status);await tick();assert.match($('accountMessage').textContent,/过期/);
''')


def test_account_card_browser(tmp_path):
    browser = next((p for p in (shutil.which('chromium'), shutil.which('google-chrome'),
                    r'C:\Program Files\Google\Chrome\Application\chrome.exe') if p and Path(p).is_file()), None)
    if not browser:
        pytest.skip('Chrome or Chromium required')
    html=(WEB/'ui.html').read_text(encoding='utf8')
    css=(WEB/'assets/ui.css').read_text(encoding='utf8')
    js=(WEB/'assets/ui.js').read_text(encoding='utf8')
    markup=html[html.index('<div class="set-group on" data-sgroup="basic">'):html.index('<div class="set-group" data-sgroup="digest">')]
    markup+=html[html.index('<dialog class="backup-confirm" id="accountDialog"'):html.index('<dialog class="backup-confirm" id="speechDialog"')]
    code='''const $=id=>document.getElementById(id),S={view:'settings'};
    async function api(url,opts){
      if(url.endsWith('status'))return {ok:true,admin:true,managed:false,owner_uid:'',qr_available:true};
      if(url.endsWith('start'))return {ok:true,state:'waiting',token:'mock',expires_in:45,
        qr_svg:btoa('<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><rect width="20" height="20"/></svg>')};
      if(url.endsWith('cancel'))return {ok:true};
      throw Error('unexpected request');
    }
    '''+js[js.index('var accountPanel='):js.index('var speechSettings=')]+'''
    (async()=>{await accountPanel.refresh();
        const advanced=$('accountAdvanced');
        if(advanced.open||$('prefAccount').querySelectorAll('details').length!==1||!advanced.contains($('accountManual')))throw Error('collapsed');
        advanced.querySelector('summary').click();
        if(!['sessdata','bilijct','accountCheck','reqInterval','riskPolicy'].every(id=>$(id).offsetHeight>0))throw Error('advanced');
        advanced.open=false;$('accountQr').click();await new Promise(r=>setTimeout(r,70));
        const image=$('accountCode'),dialog=$('accountDialog'),b=$('accountCancel').getBoundingClientRect();
        const target=document.elementFromPoint(b.x+b.width/2,b.y+b.height/2);
        if(!dialog.open || !image.naturalWidth || target!==$('accountCancel') || dialog.scrollWidth>dialog.clientWidth ||
            !($('accountMobile').offsetHeight>0))throw Error('mobile');
        target.click();if(!dialog.open&&!image.hasAttribute('src'))document.body.dataset.result='ok';
    })().catch(e=>document.body.dataset.result=e.message);'''
    page=tmp_path/'account.html'
    page.write_text('<!doctype html><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" '
                    'content="default-src \'none\';img-src data:;style-src \'unsafe-inline\';script-src \'unsafe-inline\'">'
                    '<style>'+css+'*{animation:none!important;transition:none!important}</style><body>'
                    '<button data-stab="basic" class="on"></button>'+markup+'<script>'+code+'</script>',encoding='utf8')
    frame=tmp_path/'frame.html'
    frame.write_text('<iframe width="360" height="620" src="account.html"></iframe><script>'
                     'setTimeout(()=>document.title=document.querySelector("iframe").contentDocument.body.dataset.result,600)</script>',encoding='utf8')
    result=subprocess.run([browser,'--headless','--disable-background-networking','--disable-extensions','--no-first-run',
        '--allow-file-access-from-files','--user-data-dir='+str(tmp_path/'profile'),'--window-size=800,900',
        '--virtual-time-budget=1000','--dump-dom',frame.as_uri()],capture_output=True,timeout=35,check=True)
    assert b'<title>ok</title>' in result.stdout, result.stdout[:600]
