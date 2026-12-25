"""Web settings for snapshot sampling, including upgrades from older releases."""

from pathlib import Path
import shutil
import subprocess

import pytest

from gaze.web import app


@pytest.fixture
def config_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = tmp_path / 'config.toml'
    monkeypatch.setenv('GAZE_CONFIG_PATH', str(path))
    path.write_text('[vision]\n', encoding='utf-8')
    return path


def vision():
    return app._config_payload(app._load_cfg())['vision']


def test_new_and_legacy_sampling_settings(config_file):
    new = vision()
    assert new['max_frames'] == 80 and new['frames_per_request'] == 4
    assert new['sampling_profile'] == 'balanced'
    assert new['scene_detect'] and new['deduplicate'] and new['crop_black_bars']
    config_file.write_text('[vision]\nmax_frames = 20\nframes_per_request = 8\n'
                           'min_interval_sec = 23\nscene_detect = false\nframe_long_edge = 360\n',
                           encoding='utf-8')
    old = vision()
    assert not old['scene_detect'] and old['max_frames'] == 20
    assert old['frames_per_request'] == 8 and old['min_interval_sec'] == 23
    assert old['deduplicate'] and old['crop_black_bars']
    app._apply_settings({'vision': old}, app._load_cfg())
    assert vision() == old
    change = {'scene_detect': True, 'deduplicate': False, 'crop_black_bars': False}
    app._apply_settings({'vision': change}, app._load_cfg())
    assert vision() == {**old, **change}
    app._apply_settings({'vision': {'scene_detect': False}}, app._load_cfg())
    assert vision() == {**old, 'deduplicate': False, 'crop_black_bars': False}


@pytest.mark.parametrize('profile,cap', [('economy', 32), ('balanced', 80), ('detailed', 120), ('custom', 43)])
def test_profile_and_limit_roundtrip(config_file, profile, cap):
    data = {'sampling_profile': profile, 'max_frames': cap}
    app._apply_settings({'vision': data}, app._load_cfg())
    assert app._read_raw_config()['vision'] == data
    app._apply_settings({'vision': {'deduplicate': False}}, app._load_cfg())
    loaded = vision()
    assert loaded['sampling_profile'] == profile and loaded['max_frames'] == cap


def test_unknown_profile_does_not_modify_config(config_file):
    original = config_file.read_bytes()
    with pytest.raises(app.ConfigError, match='采样精度'):
        app._apply_settings({'vision': {'sampling_profile': 'unknown', 'max_frames': 99}}, app._load_cfg())
    assert config_file.read_bytes() == original


@pytest.mark.parametrize('requested,expected', [(0, 1), (6, 6), (128, 128), (129, 128)])
def test_sampling_batch_size(config_file, requested, expected):
    app._apply_settings({'vision': {'frames_per_request': requested}}, app._load_cfg())
    assert vision()['frames_per_request'] == expected
    assert app._read_raw_config()['vision']['frames_per_request'] == expected


@pytest.mark.skipif(not shutil.which('node'), reason='requires Node.js')
def test_switching_modes_and_saving_without_network():
    web = Path(app.__file__).parent
    source = (web / 'assets/ui.js').read_text(encoding='utf-8')
    settings = source[source.index('var visionProfiles='):source.index('function schedDayButtons()')]
    markup = (web / 'ui.html').read_text(encoding='utf-8')
    for field in ('samplingProfile', 'visionAdvanced', 'resetVisionCap', 'visionModelHint', 'goVisionModel',
                  'visionMode', 'minIntervalSec', 'maxFrames', 'framesPerRequest', 'deduplicate', 'cropBlackBars'):
        assert markup.count(f'id="{field}"') == 1
    stub = r'''
const assert=require('node:assert/strict');
const nodes={}; let payload;
const document={querySelector(selector){assert.match(selector,/data-stab="basic"/);return {click(){}};}};
function $(id){return nodes[id] || (nodes[id]={value:'',style:{},dataset:{},addEventListener(name,cb){this[name]=cb;},
  checkValidity(){return true;},get valueAsNumber(){return Number(this.value);}});}
const speechSettings={attach(){return true;}};
function api(_,options){const saved=JSON.parse(options.body);assert(!('digest' in saved));assert.deepEqual(Object.keys(saved.bilibili).sort(),['request_interval','risk_policy']);assert.equal(saved.render.render_html,$('renderHtml').checked);payload=saved.vision;return new Promise(()=>{});}
function schedDayButtons(){return [];} function schedSelectedDays(){return [];}
function syncScheduleControls(){} function syncRawLinkUI(){} function syncHookFormatUI(){}
const location={href:'http://localhost/'};
'''
    check = r'''
$('sessdata').value='draft';$('bilijct').value='draft';
fillSettings({bilibili:{risk_policy:'stop',request_interval:1.2},llm:{api_key:{},base_url:'',item_model:'',digest_model:''},digest:{},web:{gateway_managed:true},
  vision:{enabled:true,scene_detect:false,min_interval_sec:23,max_frames:20,frames_per_request:8}});
assert.equal($('visionIntervalRow').hidden,false);
assert.equal($('samplingProfile').disabled,true);
assert.equal($('visionModelHint').hidden,false);
let stopped=false,opened=false;
$('visionModel').focus=$('visionModel').scrollIntoView=()=>{};
$('visionModel').click=()=>{opened=true;};
$('goVisionModel').click({stopPropagation(){stopped=true;}});
assert.ok(stopped && opened);
assert.match($('visionProfileHint').textContent,/按间隔.*20 张/);
$('visionModel').value='vision'; $('visionModel').change();
assert.equal($('visionModelHint').hidden,true);
$('visionModel').value=''; $('visionModel').change();
$('visionEnabled').checked=false; $('visionEnabled').change();
assert.equal($('visionModelHint').hidden,true);
$('visionEnabled').checked=true; $('visionEnabled').change();
$('visionMode').value='smart'; $('visionMode').change();
assert.equal($('visionIntervalRow').hidden,true);
assert.equal($('samplingProfile').disabled,false);
assert.equal($('resetVisionCap').hidden,false);
$('deduplicate').checked=false; saveSettings();
assert.equal($('sessdata').value,'draft');assert.equal($('bilijct').value,'draft');
assert.deepEqual(payload,{enabled:true,scene_detect:true,sampling_profile:'balanced',max_frames:20,frames_per_request:8,
  deduplicate:false,crop_black_bars:true});
$('resetVisionCap').click(); assert.equal($('maxFrames').valueAsNumber,80);
assert.match($('visionProfileHint').textContent,/48 张，分 6 批/);
assert.equal($('resetVisionCap').hidden,true);
for (const [profile,cap] of [['economy',32],['balanced',80],['detailed',120],['custom',120]]) {
  $('samplingProfile').value=profile; $('samplingProfile').change(); saveSettings();
  assert.equal(payload.sampling_profile,profile); assert.equal(payload.max_frames,cap);
  assert.ok($('visionProfileHint').textContent.includes(cap+' 张'));
}
assert.equal($('visionAdvanced').open,true);
$('maxFrames').value='43'; $('maxFrames').input();
assert.match($('visionProfileHint').textContent,/自定义.*43 张/);
assert.equal($('resetVisionCap').hidden,true);
$('visionMode').value='interval'; $('visionMode').change();
$('framesPerRequest').value='5'; $('cropBlackBars').checked=false; saveSettings();
assert.equal(payload.min_interval_sec,23); assert.equal(payload.scene_detect,false);
assert.equal(payload.max_frames,43); assert.equal(payload.sampling_profile,'custom');
assert.equal(payload.frames_per_request,5); assert.equal(payload.crop_black_bars,false);
'''
    subprocess.run(['node', '-'], input=stub + settings + check, encoding='utf-8', check=True, timeout=15)
