"""Hit-test the real calendar in the modal top layer, without any live user data."""
from pathlib import Path
import shutil
import subprocess

import pytest


@pytest.mark.parametrize('width,height', [(820, 560), (390, 690)])
def test_export_calendar_in_modal(tmp_path, width, height):
    browser = next((p for p in (shutil.which('chromium'), shutil.which('google-chrome'),
                    r'C:\Program Files\Google\Chrome\Application\chrome.exe') if p and Path(p).is_file()), None)
    if not browser:
        pytest.skip('Chrome or Chromium required')
    web = Path(__file__).resolve().parents[1] / 'gaze/web'
    html = (web/'ui.html').read_text('utf8')
    css = (web/'assets/ui.css').read_text('utf8')
    js = (web/'assets/ui.js').read_text('utf8')
    markup = html[html.index('<button id="dateBtn"'):html.index('<div class="content">')]
    markup += html[html.index('<div class="set-group space-layout"'):html.index('<div class="set-group" data-sgroup="backup"')].replace('set-group space-layout','set-group space-layout on')
    code = "const $=id=>document.getElementById(id),S={currentDate:'2026-12-23',today:'2026-12-24',dates:[],filter:{}};function currentDate(){return S.currentDate;}function loadDigest(){}\n"
    code += js[js.index('var DP ='):js.index('function loadState()')]
    code += js[js.index('function rpPad('):js.index('function rpRange(')]
    code += js[js.index("$('reportExport').onclick"):js.index('function storageRing(')]
    code += '''
    function hit(el){
      const r=el.getBoundingClientRect(), target=document.elementFromPoint(r.x+r.width/2,r.y+r.height/2);
      if(!target || !el.contains(target))throw Error('obscured '+(el.id||el.dataset.day));
      target.click();
    }
    try {
      const home=$('dayPop').parentNode, dialog=$('reportDownload');
      $('reportExport').click();
      const height=dialog.offsetHeight;
      if(!$('reportCalendar').hidden||$('reportFormat')||dialog.offsetWidth>345||height>210)throw Error('compact');
      hit($('reportDatePick'));
      const box=$('reportCalendar').getBoundingClientRect(),field=$('reportDatePick').getBoundingClientRect();
      if(!dialog.contains($('dayPop'))||dialog.offsetHeight!==height||box.bottom>innerHeight||box.top<0||
          (box.bottom>field.top&&box.top<field.bottom))throw Error('layout');
      hit($('dpPrev'));
      hit(document.querySelector('#dpGrid [data-day="2026-11-18"]'));
      if($('reportDate').value!=='2026-11-18'||S.currentDate!=='2026-12-23'||!dialog.open)throw Error('selection');
      if(!$('reportCalendar').hidden||$('reportDateText').textContent!=='2026-11-18')throw Error('collapse');
      hit($('reportDatePick'));
      if(document.querySelector('#dpGrid .sel').dataset.day!=='2026-11-18')throw Error('month');
      hit($('dpToday'));if($('reportDate').value!==S.today||!$('reportCalendar').hidden)throw Error('today');
      hit($('reportDatePick'));dialog.dispatchEvent(new Event('cancel',{cancelable:true}));
      if(!dialog.open||!$('reportCalendar').hidden)throw Error('escape');
      hit($('reportRange'));hit($('reportDatePick'));
      hit(document.querySelector('#dpGrid [data-day="2026-12-03"]'));
      if(!$('reportDownloadApply').disabled||$('reportCalendar').hidden)throw Error('first');
      hit($('dpPrev'));hit(document.querySelector('#dpGrid [data-day="2026-11-30"]'));
      if(!$('reportSpan').textContent.includes('2026-12-02 · 3 天')||$('reportDownloadApply').disabled)throw Error('range');
      hit($('reportDownloadTitle'));if(!dialog.open)throw Error('inside');
      hit($('reportDatePick'));
      dialog.dispatchEvent(new MouseEvent('click',{clientX:2,clientY:2,bubbles:true}));
      if(dialog.open || !$('dayPop').hidden || $('dayPop').parentNode!==home)throw Error('cancel');
      $('dateBtn').click();
      if($('dayPop').hidden||document.querySelector('#dpGrid .sel').dataset.day!=='2026-12-23')throw Error('home');
      document.body.dataset.check='passed';
    }catch(e){document.body.dataset.check=e.message;}
    '''
    child=tmp_path/'dialog.html'
    child.write_text('<!doctype html><meta charset="utf-8"><style>'+css+'*{animation:none!important;transition:none!important}</style><body><div><div>'+markup+'</div><script>'+code+'</script>',encoding='utf8')
    frame=tmp_path/'test.html'
    frame.write_text(f'<iframe width="{width}" height="{height}" src="dialog.html"></iframe><script>onload=()=>document.title=document.querySelector("iframe").contentDocument.body.dataset.check</script>',encoding='utf8')
    result=subprocess.run([browser,'--headless','--disable-background-networking','--disable-extensions','--no-first-run',
        '--allow-file-access-from-files','--user-data-dir='+str(tmp_path/'profile'),'--window-size=1100,900',
        '--dump-dom',frame.as_uri()],capture_output=True,timeout=35,check=True)
    assert b'<title>passed</title>' in result.stdout, result.stdout[:600]
