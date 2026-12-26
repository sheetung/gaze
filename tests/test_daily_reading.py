"""Exercise the panel's own renderer in a network-free real browser."""
from pathlib import Path
import json
import shutil
import subprocess

import pytest

WEB=Path(__file__).resolve().parents[1]/'gaze/web'


def reader_js():
    src=(WEB/'assets/ui.js').read_text('utf8')
    def block(start,end):
        i=src.index(start)
        return src[i:src.index(end,i)]
    return '\n'.join([block('var EC_INSTANCES','function ecMountTrend'),
        block('var S={state:', 'function api(path,opts)'), block('function fmtDur(min)', 'var TREND ='),
        block('function fmtDurText(mins)', 'function weekdayOf('),block('function speechLabel(source)', '$("report").addEventListener'),
        block('/* 主题筛选：点标签', '$("batchClose").addEventListener'), 'var job={running:false};'])


def chromium(tmp_path, file, *options):
    browser=next((v for v in (shutil.which('chromium'),shutil.which('google-chrome'),r'C:\Program Files\Google\Chrome\Application\chrome.exe') if v and Path(v).is_file()),None)
    if not browser:
        pytest.skip('Needs Chrome or Chromium')
    return subprocess.run([browser,'--headless','--disable-extensions','--no-first-run','--disable-background-networking',
        '--disable-gpu','--user-data-dir='+str(tmp_path/'profile'),'--virtual-time-budget=1600',*options,file.as_uri()],
        check=True,capture_output=True,timeout=40).stdout.decode('utf8','replace')


def shell(content,code):
    return ('<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta http-equiv="Content-Security-Policy" content="default-src \'none\';style-src \'unsafe-inline\';script-src \'unsafe-inline\';img-src data:">'
            '<style>'+(WEB/'assets/ui.css').read_text('utf8')+'</style><body>'+content+'<script>'+code.replace('</script>',r'<\/script>')+'</script></body></html>')


@pytest.mark.parametrize('width,reduced',[(360,False),(390,True),(780,False),(1140,False)])
def test_daily_interactions(tmp_path,width,reduced):
    item=dict(bvid='demo1',title='如何恢复数据',one_liner='只保留同步副本仍可能丢失数据。',status='done',evidence='strong',
              quality_score=8,completion=.8,duration_minutes=10,watch_minutes=8,up='示例',domain='tech',domain_label='科技',topics=['备份'],
              key_points=['原件与备份分开存储。'],summary='这是原来的一段长文。',url='https://example.invalid/watch?p=2',
              chapters=[dict(start=78,title='检查',label='01:18')])
    other=dict(item,bvid='demo2',domain='art',domain_label='艺术',title='色彩',completion=1,one_liner='先看明度再看颜色。',topics=['颜色'],summary='长段落。'*350)
    items=[item,item,other,dict(item,bvid='demo3',title='弱证据',evidence='weak',quality_score=10,one_liner='不应推荐'),
           dict(item,status='failed',error='示例错误',title='<img src=x>',duration_minutes=0),dict(item,bvid='demo4',title='未完成',status='pending',one_liner='')]
    js=reader_js()+'\nS.digest='+json.dumps(dict(date='2026-12-24',stats=dict(total_minutes=72),analysis=dict(overview_md='整体分析'),items=items),ensure_ascii=False)+';\n'+'''
    const check=(v,n)=>{if(!v)throw Error(n)},q=s=>document.querySelector(s);
    try{
      renderReport(S.digest);
      check(document.querySelectorAll('.brief-pick').length===2,'picks');
      check(!q('details[open]')&&!q('img[src=x]')&&q('.brief-warning'),'default');
      check(!q('img[src="x"]')&&q('.brief-item a').href.includes('?p=2'),'links');
      check(document.body.scrollWidth<=innerWidth,'layout');
      check(q('[data-shot="2"][aria-pressed=true]'),'highest ranked first');
      q('[data-shot="0"]').click();
      q('[data-step="-1"]').click();check(q('[data-step="-1"]').disabled&&q('#reelCount').textContent==='1 / 6','first');
      q('[data-step="1"]').click();check(q('#reelCount').textContent==='2 / 6','next');
      q('[data-shot="3"]').click();check(!q('#reelScene img')&&!q('#reelScene').textContent.includes('不应推荐'),'weak without art');
      q('[data-mode=unfinished]').click();check(document.querySelectorAll('.brief-item').length===4,'unfinished');
      q('[data-mode=pending]').click();check(document.querySelectorAll('.brief-item').length===2,'pending');
      q('[data-shot="2"]').click();check(q('#reelScene').textContent.includes('明度'),'switch');
      const y=scrollY,reader=q('#reelReader');
      const layout=()=>['.reel-stage','[data-read]','.reel-nav','.reel-track'].map(s=>{
        const r=q(s).getBoundingClientRect();return [r.x,r.y,r.width,r.height].join(',');
      }).join(';');
      const before=layout(),motion=matchMedia('(prefers-reduced-motion:no-preference)').matches;
      q('[data-read]').click();check(!reader.hidden&&reader.textContent.includes('色彩')&&scrollY===y,'read in place');
      check(layout()===before&&q('[data-read]').ariaExpanded==='true','stable open');
      check(getComputedStyle(reader).animationName===(motion?'reelReveal':'none'),'open motion');
      check(q('[data-mode=pending].on')&&!q('.brief-detail[open]'),'preserve filters');
      check(reader.clientHeight>120&&reader.scrollWidth<=reader.clientWidth&&document.body.scrollWidth<=innerWidth,'reader layout');
      const key=k=>reader.dispatchEvent(new KeyboardEvent('keydown',{key:k,bubbles:true}));
      const swipe=(x,y)=>{
        reader.dispatchEvent(Object.assign(new Event('touchstart',{bubbles:true}),{touches:[{clientX:180,clientY:200}]}));
        reader.dispatchEvent(Object.assign(new Event('touchend',{bubbles:true}),{touches:[],changedTouches:[{clientX:x,clientY:y}]}));
      };
      reader.scrollTop=reader.scrollHeight;swipe(175,60);
      check(reader.scrollTop>0&&reader.textContent.includes('色彩')&&q('.reel-nav').getBoundingClientRect().top>=reader.getBoundingClientRect().bottom-1,'vertical scroll');
      swipe(70,190);check(reader.textContent.includes('弱证据')&&reader.scrollTop===0,'swipe');
      swipe(275,200);check(reader.textContent.includes('色彩'),'reverse swipe');
      reader.scrollTop=100;key('ArrowRight');check(!reader.hidden&&reader.scrollTop===0&&reader.textContent.includes('弱证据'),'keyboard');
      q('[data-shot="5"]').click();key('ArrowRight');check(q('[data-step="1"]').disabled&&!reader.hidden&&q('#reelCount').textContent==='6 / 6','last');
      key('ArrowLeft');check(!reader.querySelector('img[src=x]')&&reader.textContent.includes('示例错误'),'back');
      key('Escape');check(reader.hidden&&q('[data-shot="4"][aria-pressed=true]')&&q('[data-mode=pending].on'),'collapse');
      check(layout()===before&&q('[data-read]').ariaExpanded==='false','stable collapse');
      check(getComputedStyle(q('#reelScene')).animationName===(motion?'reelReturn':'none'),'close motion');
      q('[data-fd=art]').click();check(document.querySelectorAll('.brief-item').length===1,'filter');
      q('[data-shot="0"]').click();q('[data-read]').click();check(reader.querySelector('[data-tr]')&&reader.querySelector('.brief-body a').href.includes('p=2&t=78'),'source');
      q('[data-read]').click();check(reader.hidden&&layout()===before,'same button');
      q('[data-list]').click();q('#daily-item-0 summary').click();check(q('#daily-item-0 details').open,'open');
      check(q('#daily-item-0 .brief-body a').href.includes('p=2&t=78'),'chapter');
      check(q('#daily-item-0 [data-tr]'),'original');
      const requests=[];
      window.Image=function(){
        const img=document.createElement('img');
        Object.defineProperty(img,'src',{set(url){requests.push(url);if(url.includes('original'))this.onerror();else this.onload()}});
        return img;
      };
      const sample={...S.digest.items[0],cover_original:'https://example.invalid/original',cover:'https://example.invalid/history'};
      screenItem([sample],0);
      check(requests.length===2&&requests[0].includes('original')&&requests[1].includes('history')&&q('.small-cover .reel-wash'),'small fallback');
      q('#daily-item-0 summary').click();check(!q('#daily-item-0 details').open,'close');
      q('#briefAnalysis summary').click();check(q('#briefAnalysis').open,'analysis');
      renderReport({date:'2026-12-23',items:S.digest.items.slice(3)});check(!q('.brief-pick'),'no weak pick');
      renderReport({date:'2026-12-22',items:[]});check(q('#btnFetchThis')&&!q('.brief-head')&&!q('.brief-pick'),'empty');
      document.body.dataset.result='ok';
    }catch(e){document.body.dataset.result=e.message}
    '''
    doc=tmp_path/'report.html';doc.write_text(shell('<main id="view-report"><div id="hero"></div><div id="report"></div></main>',js),encoding='utf8')
    frame=tmp_path/'frame.html';frame.write_text(f'<iframe src="report.html" width="{width}" height="700"></iframe><script>onload=()=>document.title=frames[0].document.body.dataset.result</script>',encoding='utf8')
    flags=['--force-prefers-reduced-motion'] if reduced else []
    result=chromium(tmp_path,frame,'--allow-file-access-from-files','--window-size=1250,960','--dump-dom',*flags)
    assert '<title>ok</title>' in result,result[:400]
