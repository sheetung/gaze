"""Exercise the panel's real event handlers with deferred, offline HTTP responses."""
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest


pytestmark = pytest.mark.skipif(not shutil.which('node'), reason='Node required for panel events')
WEB = Path(__file__).resolve().parents[1] / 'gaze/web'


def run_panel(scenario):
    html = (WEB / 'ui.html').read_text(encoding='utf8')
    js = (WEB / 'assets/ui.js').read_text(encoding='utf8')
    ids = re.findall(r'id="([^"]+)"', html)
    scope = html.split('<select id="backupScope"')[1].split('</select>')[0]
    options = re.findall(r'<option value="([^"]+)"( selected)?>', scope)
    program = 'const ids=' + json.dumps(ids) + ', options=' + json.dumps(options) + ';' + r'''
const assert=require('node:assert/strict'), timers=new Map(), requests=[], downloads=[];
const window={crypto:require('node:crypto').webcrypto},S={dates:[]};
function currentDate(){return '2026-12-01'}
function openDayPick(options){assert.equal(options.mode,'report')}
const setTimeout=(fn,ms)=>{timers.set(fn,ms);return fn}, clearTimeout=fn=>timers.delete(fn);
function fireTimer(){const fn=timers.keys().next().value;assert(timers.delete(fn));fn()}
class Element extends EventTarget {
  constructor(tag){super();this.tag=tag;this.dataset={};this.children=[];this.classList={toggle(){}};
    this.value='';this.textContent='';this.open=this.disabled=this.checked=false}
  showModal(){assert(!this.open);this.open=true}
  close(){this.open=false}
  removeAttribute(key){delete this[key]}
  setAttribute(key,value){this[key]=String(value)}
  append(...children){this.children.push(...children)}
  replaceChildren(){this.children=[]}
  reportValidity(){return true}
  focus(){}
  emit(type){this.dispatchEvent(new Event(type));this['on'+type]?.()}
  click(){if(this.disabled)return;
    if(this.type==='checkbox'){this.checked=!this.checked;this.emit('change')}
    if(this.href)downloads.push(this.href);
    this.emit('click')}
}
const nodes=Object.fromEntries(ids.map(id=>[id,new Element(id)])), $=id=>nodes[id];
const document={createElement:tag=>new Element(tag)};
$('backupScope').options=options.map(([value])=>({value}));
$('backupScope').value=options.find(([,selected])=>selected)[0];
const tick=()=>new Promise(r=>setImmediate(r));
function fetch(url,opts){return new Promise(resolve=>requests.push({url,...opts,
  respond:(value)=>resolve({ok:true,json:async()=>value,blob:async()=>new Blob([value])})}))}
function take(url){const req=requests.shift();assert.equal(req?.url,'./api/'+url);return req}
function post(url){const req=take(url);assert.equal(req.method,'POST');assert.equal(req.redirect,'error');return req}
function operation(req){const id=req.headers['X-Gaze-Operation'];assert.match(id,/^[0-9a-f]{32}$/);return id}
function toast(){} function loadState(){}
'''
    api_start = js.index('function api(path,opts)')
    program += js[api_start:js.index('\n}', api_start) + 2] + '\n'
    program += js[js.index('var backupState='):js.index('$("setTabs").addEventListener')]
    program += '\n(async()=>{\n' + scenario + r'''
await tick();assert.equal(requests.length,0);assert.equal(timers.size,0);
})().catch(err=>{console.error(err);process.exitCode=1});
'''
    subprocess.run(['node', '-'], input=program.encode('utf8'), check=True, timeout=15)


def test_storage_tab_reuses_totals_but_not_selection_or_cleanup_authority():
    run_panel(r'''
let now=1000;Date.now=()=>now;
const data={can_clear:true,retention_days:30,inventory:{reclaimable_bytes:1024,categories:[
 {label:'数据库',bytes:8192,count:1,cleanable:false},
 {key:'covers',label:'封面',bytes:1024,count:1,cleanable:true}]}};
assert(!$('storageProtected')&&!$('reportDaysHint'));
enterStorage();leaveStorage();enterStorage();assert.equal(requests.length,1);
take('storage').respond(data);await tick();
assert.equal($('storageCategories').children.length,1);
assert.equal($('storageTotal').textContent,'9 KiB');
assert.equal($('storageAppSize').textContent,'8 KiB');
assert.equal($('storagePotential').textContent,'1 KiB');
assert.equal($('arcReports').visibility,'hidden');
$('storageManage').click();assert($('storageOptions').open&&!$('storageDialog').open);
$('storageClose').click();$('reportManage').click();assert($('reportOptions').open);
const box=$('storageCategories').children[0].children[0].children[0];
box.click();leaveStorage();now+=299999;enterStorage();assert.equal(requests.length,0);
assert(!box.checked&&$('storageClear').disabled);
assert(!$('storageOptions').open&&!$('reportOptions').open);
now++;enterStorage();assert.equal($('storageTotal').textContent,'9 KiB');
take('storage').respond(data);await tick();
$('storageRefresh').click();take('storage').respond({...data,retention_days:14});await tick();
assert.equal($('reportDays').value,14);
assert.match($('reportPolicy').textContent,/14/);
storageRing(1024,256,128,2048);
assert.equal($('storageAppSize').textContent,'640 B');
assert.equal($('storageReportSize').textContent,'128 B');
assert.match($('storageRatio').textContent,/50%/);
$('arcCache').emit('pointerenter');assert.equal($('storageTotal').textContent,'256 B');
assert.equal($('spaceLabel').textContent,'可清理缓存');assert.match($('storageRatio').textContent,/25%/);
$('arcCache').emit('pointerleave');assert.equal($('storageTotal').textContent,'1 KiB');
$('legendReports').emit('focusin');assert.equal($('storageTotal').textContent,'128 B');
$('cardApp').emit('pointerenter');assert.equal($('storageTotal').textContent,'640 B');
$('reportExport').click();assert($('reportDownload').open&&!$('reportOptions').open);
$('reportDate').value='2026-12-01';
$('reportDownloadMd').click();
take('report?date=2026-12-01&download=md').respond('fixture');await tick();
assert.equal(downloads.length,1);assert(!$('reportDownload').open);fireTimer();
storageRing(1000000,1,0,10000000000);
assert.equal($('arcCache').visibility,'visible');assert.equal($('arcCache')['stroke-linecap'],'butt');
storageRing(0,0,0,0);assert.equal($('arcApp').visibility,'hidden');
assert.equal($('storageRatio').textContent,'');
''')


def test_inventory_plan_cancel_confirm_refresh_retention_and_permissions():
    run_panel(r'''
const data={can_clear:true,retention_days:30,inventory:{free_bytes:8192,total_bytes:16384,skipped:1,categories:[
  {key:'database',label:'数据库',count:1,bytes:8192,cleanable:false},
  {key:'temporary',label:'临时文件',note:'仅过期残留',count:4,bytes:4096,cleanable:true}]}};
const boxes=()=>$('storageCategories').children.flatMap(row=>row.children[0].children.filter(el=>el.tag==='input'));
$('storageRefresh').click();take('storage').respond(data);await tick();
assert.equal(boxes().length,1);assert.equal($('storageTotal').textContent,'12 KiB');
assert.match($('storageOther').textContent,/跳过 1/);assert($('storageClear').disabled);
boxes()[0].click();$('storageClear').click();$('storageClear').click();
const plan=post('storage/plan');assert.deepEqual(JSON.parse(plan.body),{kinds:['temporary']});
assert(!requests.length&&!$('storageDialog').open);
const summary={kinds:['temporary'],count:3,bytes:2048};
plan.respond({ok:true,token:'first',summary});await tick();
assert($('storageDialog').open);assert.match($('storagePrompt').textContent,/仅过期残留[\s\S]*3 个文件，共 2 KiB/);
$('storageCancel').click();$('storageApply').click();assert(!requests.length);
$('storageClear').click();post('storage/plan').respond({ok:true,token:'second',summary});await tick();
$('storageApply').click();$('storageApply').click();
const run=post('storage/execute');assert.deepEqual(JSON.parse(run.body),{token:'second'});
run.respond({ok:true,removed:1,bytes:1024,failed:1,skipped:1});await tick();
take('storage').respond(data);await tick();assert.match($('storageMsg').textContent,/失败 1.*跳过 1/);
boxes()[0].click();$('storageClear').click();
post('storage/plan').respond({ok:true,token:'bad',summary:{...summary,kinds:['database']}});await tick();
assert(!$('storageDialog').open);assert.match($('storagePlanMsg').textContent,/预览失败/);
$('storageClear').click();const pending=post('storage/plan');leaveStorage();
pending.respond({ok:true,token:'late',summary});await tick();assert(!$('storageDialog').open);
take('storage').respond(data);await tick();assert($('storageClear').disabled);
$('reportDays').valueAsNumber=7;$('reportSave').click();assert($('reportDialog').open&&!requests.length);
$('reportApply').click();const retention=post('storage/retention');assert.deepEqual(JSON.parse(retention.body),{days:7});
retention.respond({ok:true,removed:0,bytes:0});await tick();take('storage').respond({...data,can_clear:false});await tick();
assert.equal(boxes().length,0);assert($('reportSave').disabled&&$('storageClear').disabled);
''')


def test_streaming_download_file_preview_progress_and_restore():
    run_panel(r'''
const status={allowed:true,streaming:true,scopes:['compact','data'],sizes:{database:2**34},
  max_expanded_bytes:100,free_bytes:2**36};
enterBackup();take('backup/status').respond(status);await tick();
assert.equal($('backupScope').value,'compact');assert(!$('backupCreate').disabled);
$('backupPassword').value='test-only';$('backupCreate').click();$('backupCreate').click();
const prepare=post('backup/prepare'), id=operation(prepare);
assert.deepEqual(JSON.parse(prepare.body),{scope:'compact',credentials:false,password:'test-only'});
assert.equal($('backupPassword').value,'');assert(!requests.length&&$('backupControls').disabled);
fireTimer();take('backup/progress?id='+id).respond({ok:true,stage:'打包',done:1024,total:2048});await tick();
assert.match($('backupCreateMsg').textContent,/打包.*1 KiB.*2 KiB/);
fireTimer();const late=take('backup/progress?id='+id);
prepare.respond({ok:true,token:'one+use',size:2**33});await tick();
late.respond({stage:'过时'});await tick();assert.match($('backupCreateMsg').textContent,/8 GiB/);
assert.deepEqual(downloads,['./api/backup/download?token=one%2Buse']);
fireTimer();assert(!$('backupDownload').href&&$('backupDownload').hidden);
const file={size:2**33,arrayBuffer(){throw Error('whole file read')}};
$('backupFile').files=[file];$('backupFile').emit('change');$('backupUnlock').value='a/b';
$('backupInspect').click();const preview=post('backup/preview');assert.notEqual(operation(preview),id);
assert.equal(file,preview.body);assert.equal(preview.headers['X-Gaze-Backup-Password'],'a%2Fb');
preview.respond({ok:true,token:'preview',manifest:{scope:'compact'},restorable_parts:['database','settings']});await tick();
assert(!$('backupPreview').hidden);$('backupSettingsPart').checked=false;
$('backupRestore').click();$('backupConfirmCancel').click();assert(!requests.length);
$('backupRestore').click();$('backupConfirmApply').click();$('backupConfirmApply').click();
const restore=post('backup/restore');assert.deepEqual(JSON.parse(restore.body),{token:'preview',parts:['database']});
fireTimer();take('backup/progress?id='+operation(restore)).respond({stage:'切换',done:1,total:3,unit:'steps'});await tick();
assert.match($('backupInspectMsg').textContent,/切换.*1 \/ 3/);
restore.respond({ok:true});await tick();take('backup/status').respond(status);await tick();
assert($('backupPreview').hidden&&!$('backupControls').disabled);
$('backupCreate').click();post('backup/prepare').respond({ok:false,error:'磁盘不足'});await tick();
assert.match($('backupCreateMsg').textContent,/磁盘不足/);assert.equal(downloads.length,1);
$('backupCreate').click();const stale=post('backup/prepare');leaveBackup();
stale.respond({ok:true,token:'late',size:33});await tick();assert.equal(downloads.length,1);
enterBackup();take('backup/status').respond({...status,streaming:false,scopes:['data'],sizes:{database:120,cache:0,exports:0}});await tick();
assert.equal($('backupScope').value,'data');assert($('backupCreate').disabled);
enterBackup();take('backup/status').respond({allowed:false});await tick();
assert($('backupControls').disabled);$('backupCreate').click();
''')
