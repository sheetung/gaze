
(function(){
"use strict";
var EC_INSTANCES = [];
function ecColors(){
  var cs = getComputedStyle(document.documentElement);
  return {
    text: cs.getPropertyValue("--text").trim() || "#111",
    muted: cs.getPropertyValue("--muted").trim() || "#777",
    line: cs.getPropertyValue("--line-soft").trim() || "rgba(0,0,0,.08)",
    accent: cs.getPropertyValue("--accent").trim() || "#e5484d",
    accent2: cs.getPropertyValue("--accent-2").trim() || "#ff8585",
    surface: cs.getPropertyValue("--surface-solid").trim() || "#fff",
    ok: cs.getPropertyValue("--ok").trim() || "#16a34a",
    warn: cs.getPropertyValue("--warn").trim() || "#d97706"
  };
}
function ecMount(el, opt){
  if (!el || !window.echarts) return null;
  ecSweep();
  var prev = window.echarts.getInstanceByDom(el);
  if (prev) prev.dispose();
  var lastW = el.clientWidth;
  var ch = window.echarts.init(el);
  ch.setOption(opt);
  var rec = {chart: ch, ro: null, el: el};
  EC_INSTANCES.push(rec);
  if (window.ResizeObserver) {
    var ro = new ResizeObserver(function(){
      if (ch.isDisposed()) { ro.disconnect(); return; }
      var w = el.clientWidth;
      if (w > 0 && w !== lastW) { lastW = w; ch.resize(); }
    });
    ro.observe(el);
    rec.ro = ro;
  }
  return ch;
}
/* 切日期 / 切页 / 重绘前，释放已经从文档里移除的图表实例与其 ResizeObserver */
function ecSweep(){
  EC_INSTANCES = EC_INSTANCES.filter(function(rec){
    var chart = rec && rec.chart, el = rec && rec.el;
    var alive = !!chart && !chart.isDisposed() && !!el && el.isConnected;
    if (!alive) {
      try { if (rec && rec.ro) rec.ro.disconnect(); } catch (e) {}
      try { if (chart && !chart.isDisposed()) chart.dispose(); } catch (e) {}
    }
    return alive;
  });
}
window.addEventListener("resize", function(){
  ecSweep();
  EC_INSTANCES.forEach(function(rec){
    try { if (rec.chart && !rec.chart.isDisposed()) rec.chart.resize(); } catch(e){}
  });
});
function ecTooltipBase(c){
  return {
    confine: true,
    backgroundColor: c.surface,
    borderColor: c.line,
    borderWidth: 1,
    textStyle: { color: c.text, fontSize: 12 },
    extraCssText: "border-radius:10px;box-shadow:0 8px 24px rgba(0,0,0,.18);backdrop-filter:blur(12px);"
  };
}
function ecMountHourly(el, slots){
  var c = ecColors();
  return ecMount(el, {
    animationDuration: 750, animationEasing: "cubicOut",
    grid: { left: 6, right: 6, top: 12, bottom: 22, containLabel: false },
    tooltip: Object.assign({ trigger: "axis", axisPointer: { type: "none" },
      formatter: function(p){ var it = p[0]; return esc(it.name) + " 时 · <b>" + esc(it.value) + "</b> 分钟"; }
    }, ecTooltipBase(c)),
    xAxis: {
      type: "category", data: slots.map(function(s){ return s.k.slice(0, 2); }),
      axisLine: { show: false }, axisTick: { show: false },
      axisLabel: { color: c.muted, fontSize: 10, interval: 2 }
    },
    yAxis: { type: "value", show: false },
    series: [{
      type: "bar", barMaxWidth: 14,
      data: slots.map(function(s){
        return { value: s.v, itemStyle: { color: s.v > 0 ? c.accent : c.line, borderRadius: [6, 6, 2, 2] } };
      }),
      emphasis: { itemStyle: { shadowBlur: 10, shadowColor: "rgba(229,72,77,.35)" } }
    }]
  });
}
function ecMountDonut(el, items, centerTop, centerSub){
  var c = ecColors();
  var pal = [c.accent, "#3b82f6", c.ok, c.warn, "#8b5cf6", "#64748b"];
  var data = (items || []).filter(function(x){ return (x.val || 0) > 0; }).map(function(x, i){
    return { name: x.label, value: x.val, itemStyle: { color: x.color || pal[i % pal.length] } };
  });
  if (!data.length) return null;
  return ecMount(el, {
    animationDuration: 750, animationEasing: "cubicOut",
    tooltip: Object.assign({ trigger: "item",
      formatter: function(p){ return esc(p.name) + "：<b>" + esc(p.value) + "</b> (" + esc(p.percent) + "%)"; }
    }, ecTooltipBase(c)),
    title: centerTop ? {
      text: centerTop, subtext: centerSub || "", left: "center", top: "36%", itemGap: 2,
      textStyle: { color: c.text, fontSize: 13, fontWeight: 700 },
      subtextStyle: { color: c.muted, fontSize: 10 }
    } : undefined,
    series: [{
      type: "pie", radius: ["60%", "84%"], center: ["50%", "50%"],
      padAngle: 3, itemStyle: { borderRadius: 6 },
      label: { show: false }, labelLine: { show: false },
      emphasis: { scale: true, scaleSize: 5 },
      data: data
    }]
  });
}
function ecMountTrend(el, data){
  var c = ecColors();
  var metric = TREND.metric === "videos" ? "videos" : "minutes";
  var unit = metric === "videos" ? "条" : "分钟";
  var vals = data.map(function(d){ return metric === "videos" ? (d.videos || 0) : Number((d.minutes || 0).toFixed(1)); });
  var ma = vals.map(function(_, i){
    var s = vals.slice(Math.max(0, i - 6), i + 1);
    return Number((s.reduce(function(a, b){ return a + b; }, 0) / s.length).toFixed(1));
  });
  var ch = ecMount(el, {
    animationDuration: 900, animationEasing: "cubicOut",
    grid: { left: 48, right: 16, top: 18, bottom: 28 },
    tooltip: Object.assign({
      trigger: "axis", renderMode: "richText",
      axisPointer: { type: "line", lineStyle: { color: c.accent, type: "dashed", width: 1 } }
    }, ecTooltipBase(c)),
    xAxis: {
      type: "category", boundaryGap: false,
      data: data.map(function(d){ return d.date.slice(5); }),
      axisLine: { show: false }, axisTick: { show: false },
      axisLabel: { color: c.muted, fontSize: 11 }
    },
    yAxis: {
      type: "value", splitNumber: 4,
      splitLine: { lineStyle: { color: c.line } },
      axisLabel: { color: c.muted, fontSize: 11, formatter: "{value} " + (metric === "videos" ? "条" : "分") }
    },
    series: [
      {
        name: metric === "videos" ? "观看条数" : "观看时长",
        type: "line", smooth: 0.42, symbol: "circle", symbolSize: 6, showSymbol: data.length <= 20,
        lineStyle: { color: c.accent, width: 2.6 },
        itemStyle: { color: c.accent, borderColor: c.surface, borderWidth: 2 },
        areaStyle: {
          color: new window.echarts.graphic.LinearGradient(0, 0, 0, 1, [
            { offset: 0, color: c.accent.indexOf("#") === 0 ? c.accent + "40" : "rgba(229,72,77,.25)" },
            { offset: 1, color: "rgba(229,72,77,0)" }
          ])
        },
        data: vals
      },
      {
        name: "7 日均值",
        type: "line", smooth: 0.42, symbol: "none",
        lineStyle: { color: c.muted, width: 1.5, type: "dashed" },
        data: ma
      }
    ]
  });
  if (ch) {
    ch.on("click", function(p){
      if (data[p.dataIndex]) jumpToDate(data[p.dataIndex].date);
    });
  }
  return ch;
}
function ecMountRadar(el, buckets){
  var c = ecColors();
  var list = (buckets || []).slice(0, 6);
  if (list.length < 3) return null;
  var maxVal = Math.max.apply(null, list.map(function(b){ return Math.round((b.share || 0) * 100); })) || 100;
  var ceil = Math.min(100, Math.max(15, Math.ceil(maxVal * 1.15)));
  return ecMount(el, {
    animationDuration: 850, animationEasing: "cubicOut",
    tooltip: Object.assign({ trigger: "item", renderMode: "richText" }, ecTooltipBase(c)),
    radar: {
      radius: "62%", center: ["50%", "52%"],
      indicator: list.map(function(b){ return { name: b.label, max: ceil }; }),
      axisName: { color: c.muted, fontSize: 11 },
      splitArea: { areaStyle: { color: ["transparent", "rgba(128,128,128,.04)"] } },
      splitLine: { lineStyle: { color: c.line } },
      axisLine: { lineStyle: { color: c.line } }
    },
    series: [{
      type: "radar",
      data: [{
        value: list.map(function(b){ return Math.round((b.share || 0) * 100); }),
        name: "兴趣占比 (%)",
        symbol: "circle", symbolSize: 6,
        lineStyle: { color: c.accent, width: 2.2 },
        itemStyle: { color: c.accent, borderColor: c.surface, borderWidth: 2 },
        areaStyle: { color: c.accent.indexOf("#") === 0 ? c.accent + "38" : "rgba(229,72,77,.22)" }
      }]
    }]
  });
}
function ecMountWeekday(el, names, avgs){
  var c = ecColors();
  return ecMount(el, {
    animationDuration: 750, animationEasing: "cubicOut",
    grid: { left: 6, right: 6, top: 14, bottom: 24, containLabel: false },
    tooltip: Object.assign({ trigger: "axis", axisPointer: { type: "none" },
      formatter: function(p){ var it = p[0]; return esc(it.name) + "日均 · <b>" + esc(it.value) + "</b> 分钟"; }
    }, ecTooltipBase(c)),
    xAxis: { type: "category", data: names, axisLine: { show: false }, axisTick: { show: false }, axisLabel: { color: c.muted, fontSize: 11 } },
    yAxis: { type: "value", show: false },
    series: [{
      type: "bar", barMaxWidth: 24,
      data: avgs.map(function(v, i){
        return { value: v, itemStyle: { color: i >= 5 ? c.accent : c.text, opacity: i >= 5 ? 1 : .78, borderRadius: [7, 7, 3, 3] } };
      })
    }]
  });
}
var S={state:null,digest:null,filter:{domain:"",topic:""},profile:null,models:[],modelField:"itemModel",view:"report"};

/* 当前选中的日期：以日期输入框为准 */
function currentDate(){ return S.currentDate || ""; }
function $(id){return document.getElementById(id);}
function esc(s){return String(s==null?"":s).replace(/[&<>"']/g,function(c){
  return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c];});}
/* 只放行 http/https 协议，其余（javascript:、data:、vbscript: 等）一律返回空串 */
function safeUrl(u){
  var s=String(u==null?"":u).trim();
  return /^https?:\/\//i.test(s)?s:"";
}
function toast(msg){
  var t=$("toast"); t.textContent=msg; t.classList.add("on");
  clearTimeout(t._h); t._h=setTimeout(function(){t.classList.remove("on");},2200);
}

/* ---------------- Markdown ---------------- */
function md(src){
  var lines=String(src||"").split(/\r?\n/),out=[],list=null,table=null,quote=false;
  function closeAll(){ if(list){out.push("</"+list+">");list=null;}
    if(table){out.push("</table>");table=null;}
    if(quote){out.push("</blockquote>");quote=false;} }
  function inline(t){
    return esc(t)
      .replace(/\*\*([^*]+)\*\*/g,"<strong>$1</strong>")
      .replace(/`([^`]+)`/g,"<code>$1</code>")
      .replace(/(^|[^*])\*([^*]+)\*/g,"$1<em>$2</em>")
      .replace(/\[([^\]]+)\]\((https?:[^)\s]+)\)/g,'<a href="$2" target="_blank" rel="noopener">$1</a>');
  }
  lines.forEach(function(raw){
    var line=raw.replace(/\s+$/,"");
    var h=/^(#{1,4})\s+(.*)$/.exec(line);
    if(h){closeAll();var lv=Math.min(4,h[1].length+1);
      out.push("<h"+lv+">"+inline(h[2])+"</h"+lv+">");return;}
    if(/^\s*\|.*\|\s*$/.test(line)){
      var cells=line.trim().replace(/^\||\|$/g,"").split("|").map(function(c){return c.trim();});
      if(cells.every(function(c){return /^:?-{2,}:?$/.test(c);}))return;
      if(!table){out.push("<table>");table=true;}
      out.push("<tr>"+cells.map(function(c){return "<td>"+inline(c)+"</td>";}).join("")+"</tr>");
      return;
    } else if(table){out.push("</table>");table=null;}
    var ul=/^\s*[-*]\s+(.*)$/.exec(line),ol=/^\s*\d+\.\s+(.*)$/.exec(line);
    if(ul||ol){var want=ul?"ul":"ol";
      if(list!==want){if(list)out.push("</"+list+">");out.push("<"+want+">");list=want;}
      out.push("<li>"+inline((ul||ol)[1])+"</li>");return;}
    if(/^>\s?/.test(line)){
      if(list){out.push("</"+list+">");list=null;}
      if(!quote){out.push("<blockquote>");quote=true;}
      out.push("<p>"+inline(line.replace(/^>\s?/,""))+"</p>");return;}
    if(!line.trim()){closeAll();return;}
    closeAll(); out.push("<p>"+inline(line)+"</p>");
  });
  closeAll();
  return out.join("");
}

var EV={strong:["字幕完整","ev-strong"],medium:["部分字幕/画面","ev-medium"],
        weak:["仅标题简介",""],unknown:["未知",""]};

/* ---------------- API ---------------- */
function api(path,opts){
  return fetch(path,opts).then(function(r){
    return r.json().then(function(j){
      if(!r.ok||j.ok===false) throw new Error(j.error||("HTTP "+r.status));
      return j;
    });
  });
}

/* ---------------- Hero ---------------- */
function fmtDur(min){
  min=Number(min||0);
  if(min<60) return {v:Math.round(min)+"",u:"分钟"};
  var h=Math.floor(min/60), m=Math.round(min%60);
  return {v:h+"", u:"小时"+(m?" "+m+" 分":"")};
}
function briefLine(it){
  return [it.one_liner].concat(it.key_points||[]).find(function(line){
    return typeof line==='string'&&line.trim()&&line.trim()!==String(it.title||'').trim();
  })||'';
}
function dailyPicks(items){
  var pool=[];
  items.forEach(function(it,index){
    var line=briefLine(it).trim();
    if(it.status!=='done'||it.error||!line||!['strong','medium'].includes(it.evidence)) return;
    var quality=Number(it.quality_score);
    if(!Number.isFinite(quality)||quality<5||quality>10) return;
    var score=quality+(it.evidence==='strong'?1:0)+Math.min(1,Math.max(0,Number(it.completion)||0))+
      (it.key_points&&it.key_points.length ? 0.5 : 0)-(it.ads&&it.ads.length?1:0);
    pool.push({it:it,index:index,line:line,score:score,topic:(it.topics||[])[0]||it.domain||''});
  });
  var picks=[],seen=new Set(),topics=new Set(),authors=new Set();
  function rank(p){return p.score-(topics.has(p.topic)?2:0)-(authors.has(p.it.up)?1:0);}
  while(pool.length&&picks.length<3){
    var p=pool.reduce(function(best,candidate){return rank(candidate)>rank(best)?candidate:best;});
    var keys=['id:'+p.it.bvid,'text:'+p.line,'title:'+p.it.title];
    picks.push(p);keys.forEach(function(k){seen.add(k);});
    pool=pool.filter(function(row){return !seen.has('id:'+row.it.bvid)&&!seen.has('text:'+row.line)&&!seen.has('title:'+row.it.title);});
    if(p.topic) topics.add(p.topic);
    if(p.it.up) authors.add(p.it.up);
  }
  return picks;
}
function renderHero(d,picks){
  var items=d.items||[],s=d.stats||{},dur=fmtDur(Math.round(s.total_minutes||0));
  if(!items.length){$('hero').replaceChildren();return;}
  if(picks.length){
    $('hero').innerHTML='<div class="reel-heading"><h1>今日放映</h1><time>'+esc(d.date)+'</time><span>'+esc(dur.v)+' '+esc(dur.u)+' · '+items.length+' 条</span></div>';
    return;
  }
  var groups=new Map();
  items.forEach(function(it){
    var label=it.domain_label||it.category;
    if(!label||label==='其他'||label==='未知') return;
    groups.set(label,(groups.get(label)||0)+1);
  });
  var top=Array.from(groups).sort(function(a,b){return b[1]-a[1];})[0];
  var title=top&&top[1]>1?'这一天，<em>'+top[1]+' 条</em>视频与'+esc(top[0])+'有关':'这一天的观看回顾';
  var count=items.filter(function(it){return it.status==='done'&&!it.error;}).length;
  $('hero').innerHTML='<header class="brief-head"><div><div class="brief-date">'+esc(d.date)+'　/　观看日报</div><h1>'+title+'</h1></div>'+
    '<div class="brief-stats"><span><b>'+esc(dur.v)+'</b> '+esc(dur.u)+'<small>估算观看</small></span><span><b>'+items.length+'</b> 条<small>观看记录</small></span><span><b>'+count+'</b> 条<small>已有总结</small></span></div></header>';
}
function briefCover(it,index){
  var src=safeUrl(it.cover),progress=Math.round(Math.min(1,Math.max(0,Number(it.completion)||0))*100);
  return '<span class="brief-cover tone-'+index%3+'"><span class="brief-mark" aria-hidden="true">'+esc(it.domain_label||it.category||'观己')+'</span>'+
    (src?'<img src="./thumb?u='+esc(encodeURIComponent(src))+'&v=2" alt="" loading="lazy" onerror="this.remove()">':'')+
    (it.duration_minutes>0?'<small>'+esc(fmtDurText(it.duration_minutes))+'</small>':'')+
    (progress?'<i style="width:'+progress+'%" title="观看进度 '+progress+'%"></i>':'')+'</span>';
}
function screeningHtml(items,picks){
  if(!picks.length) return '';
  var chosen=new Set(picks.map(function(p){return p.index;}));
  var shots=items.map(function(it,index){return {it:it,index:index};}).sort(function(a,b){return String(a.it.watched_at).localeCompare(String(b.it.watched_at));});
  return '<section class="screening" aria-label="今日放映"><div class="reel-stage"><div id="reelScene" aria-live="polite"></div>'+
    '<div id="reelReader" tabindex="0" role="region" aria-label="视频详情" hidden></div>'+
    '<div class="reel-nav"><button type="button" data-read aria-controls="reelReader" aria-expanded="false"></button><span id="reelCount"></span><button type="button" data-step="-1" aria-label="上一条">‹</button><button type="button" data-step="1" aria-label="下一条">›</button></div></div>'+
    '<div class="brief-row"><h2>这一天的片段</h2><button type="button" data-list>全部视频 ↓</button></div>'+
    '<div class="reel-track" aria-label="按观看时间排列">'+shots.map(function(row){
      var it=row.it,i=row.index,featured=chosen.has(i);
      return '<button type="button" class="reel-shot'+(featured?' brief-pick':'')+'" data-shot="'+i+'" aria-pressed="false" title="'+esc(it.title)+'">'+
        '<time>'+esc(it.watched_at)+(featured?' <b>精选</b>':'')+'</time>'+briefCover(it,i)+'<span class="shot-name">'+esc(it.title)+'</span></button>';
    }).join('')+'</div></section>';
}
function screenItem(items,index){
  var scene=$('reelScene'),it=items[index];
  if(!scene||!it) return;
  var track=scene.closest('.screening').querySelector('.reel-track'),buttons=Array.from(track.children);
  var position=buttons.findIndex(function(b){return Number(b.dataset.shot)===index;});
  if(position<0) return;
  var current=buttons[position];
  buttons.forEach(function(b){b.setAttribute('aria-pressed',String(b===current));});
  track.scrollLeft=current.offsetLeft-(track.clientWidth-current.offsetWidth)/2;
  $('reelCount').textContent=(position+1)+' / '+buttons.length;
  var nav=$('reelCount').parentNode;
  nav.querySelector('[data-step="-1"]').disabled=position===0;
  nav.querySelector('[data-step="1"]').disabled=position===buttons.length-1;
  nav.classList.toggle('single',buttons.length===1);
  var strong=it.status==='done'&&!it.error&&['strong','medium'].includes(it.evidence);
  var line=strong&&briefLine(it).trim(),title=line||it.title;
  var intro=strong?(it.key_points||[]).find(function(p){return typeof p==='string'&&p.trim()&&p.trim()!==line;}):'';
  var reason=it.error||it.status==='failed'?'总结未完成':it.status!=='done'?'尚未总结':it.evidence==='weak'?'仅依据标题与简介':'依据未标明';
  var text=strong?(intro||(line?it.title:'')):reason;
  scene.innerHTML='<div class="reel-art tone-'+index%3+'"></div><div class="reel-copy"><div class="reel-kicker">'+
    esc(it.domain_label||it.category||'回看')+'　/　'+esc(it.watched_at)+(current.classList.contains('brief-pick')?'　✦ 精选':'')+'</div>'+
    '<h2>'+esc(title)+'</h2><p>'+esc(text)+'</p><div class="reel-by"><span>'+esc(it.up||'—')+' · 看了 '+esc(String(it.watch_minutes||0))+' 分钟</span></div></div>';
  var toggle=nav.querySelector('[data-read]');
  toggle.dataset.read=line?'读重点':'查看详情';
  if($('reelReader').hidden) toggle.textContent=toggle.dataset.read+' ↓';
  if(!$('reelReader').hidden) setReading(it,true);
  var art=scene.firstElementChild;
  var urls=Array.from(new Set([safeUrl(it.cover_original),safeUrl(it.cover)].filter(Boolean)));
  function loadNext(){
    if(!urls.length||!art.isConnected) return;
    var image=new Image();image.alt='';image.decoding='async';
    image.onerror=loadNext;
    image.onload=function(){
      if(!art.isConnected) return;
      var small=image.naturalWidth<960||image.naturalHeight<470||image.naturalWidth<image.naturalHeight;
      art.classList.toggle('small-cover',small);
      var wash=image.cloneNode();wash.className='reel-wash';
      art.append(wash,image);
    };
    image.src='./thumb?u='+encodeURIComponent(urls.shift())+'&v=2';
  }
  loadNext();
}

function setReading(it,open){
  var reader=$('reelReader'),stage=reader.parentNode;
  stage.classList.toggle('reading',open);
  var toggle=stage.querySelector('[data-read]');
  toggle.setAttribute('aria-expanded',String(open));
  toggle.textContent=open?'收起 ↑':toggle.dataset.read+' ↓';
  reader.hidden=!open;
  if(!open){reader.replaceChildren();return;}
  var url=safeUrl(it.url);
  reader.innerHTML='<header><small>'+esc(it.watched_at)+' · '+esc(it.up||'未知作者')+'</small><h2>'+
    (url?'<a href="'+esc(url)+'" target="_blank" rel="noopener">'+esc(it.title)+' ↗</a>':esc(it.title))+'</h2></header>'+
    (it.status!=='done'&&!it.error?'<p>这条视频尚未总结。</p>':'')+
    (it.status==='done'&&!it.error&&['strong','medium'].includes(it.evidence)&&it.one_liner?'<p class="reader-lead">'+esc(it.one_liner)+'</p>':'')+
    videoDetails(it,true);
  reader.scrollTop=0;
}

/* ---------------- 图表 ---------------- */
function renderCharts(d){
  var s=d.stats||{};
  var html='<div class="grid-3">';

  // 时段分布
  var hourly=s.hourly_distribution||{};
  var slots=[];
  for(var h=0;h<24;h++){
    var key=(h<10?"0"+h:h)+":00";
    slots.push({k:key,v:hourly[key]||0});
  }
  var maxV=Math.max.apply(null,slots.map(function(x){return x.v;}))||1;
  var peakSlot=slots.reduce(function(best,x){return x.v>(best?best.v:0)?x:best;},null);
  html+='<div class="panel"><h3>观看时段分布'+
    (peakSlot&&peakSlot.v>0?'<span class="muted" style="margin-left:auto;font-weight:500;font-size:11.5px;font-family:var(--mono)">高峰 '+peakSlot.k.slice(0,2)+'时 · '+peakSlot.v+'分</span>':'')+
    '</h3><div id="ecHourly" style="width:100%;height:150px"></div></div>';

  // 内容依据 + 分区
  var mix=s.evidence_mix||{}, keys=Object.keys(mix);
  var colors={strong:"var(--ok)",medium:"var(--warn)",weak:"var(--accent)",unknown:"var(--muted)"};
  html+='<div class="panel"><h3>内容依据</h3>';
  html+='<div class="donut" style="gap:16px">';
  html+='<div id="ecEvidence" style="width:96px;height:96px;flex:none"></div>';
  html+='<div class="legend" style="flex:1">';
  keys.forEach(function(k){
    html+='<div class="row"><span class="sw" style="background:'+(colors[k]||"var(--muted)")+'"></span>'+
      esc((EV[k]&&EV[k][0])||k)+'<span class="n">'+mix[k]+'</span></div>';
  });
  if(!keys.length) html+='<div class="row muted">暂无数据</div>';
  html+='</div></div>';

  var cats=s.categories||{},ck=Object.keys(cats);
  if(ck.length){
    html+='<h3 style="margin-top:16px">分区分布</h3><div class="barlist">';
    var maxC=Math.max.apply(null,ck.map(function(k){return cats[k];}))||1;
    ck.slice(0,6).forEach(function(k,idx){
      var pct=Math.max(6,Math.round(cats[k]/maxC*100));
      html+='<div class="bl-row" style="grid-template-columns:68px 1fr 34px;padding:3px 0">'+
        '<div class="bl-name" title="'+esc(k)+'">'+esc(k)+'</div>'+
        '<div class="bl-track"><i style="width:'+pct+'%;background:'+(idx===0?'var(--accent)':'var(--text)')+'"></i></div>'+
        '<div class="bl-val">'+cats[k]+'</div></div>';
    });
    html+='</div>';
  }
  html+='</div>';   // 关闭内容依据面板

  // 高频标签（跨整行）
  var tags=s.top_tags||{},tk=Object.keys(tags);
  if(tk.length){
    html+='<div class="panel" style="grid-column:1/-1"><h3>高频标签</h3><div class="tagcloud">';
    tk.slice(0,18).forEach(function(k){
      html+='<span>'+esc(k)+'<b>'+tags[k]+'</b></span>';
    });
    html+='</div></div>';
  }
  html+='</div>';
  return html;
}

/* ---------------- 日报正文 ---------------- */
function renderReport(d){
  var picks=dailyPicks(d.items||[]);
  renderHero(d,picks);
  var a=d.analysis||{};
  var s=d.stats||{},items=d.items||[];
  var mainHtml='', asideHtml='';

  if(a.overview_md){
    mainHtml+='<div class="sec"><div class="sec-head"><h2>整体分析</h2>'+
      '</div>'+
      '<div class="prose">'+md(a.overview_md)+'</div></div>';
  }else{
    mainHtml+='<div class="sec"><div class="prose muted">这一天还没有生成整体分析。'+
      '点右上角「生成」生成这一天的日报。</div></div>';
  }
  var stats=['完播率 '+Math.round((s.completion_rate||0)*100)+'%','单条中位观看 '+(s.median_watch_minutes||0)+' 分钟',
    '最长连续观看 '+(s.longest_session_minutes||0)+' 分钟'];
  if(s.first_view) stats.push(s.first_view+' – '+s.last_view);
  (s.top_ups||[]).slice(0,2).forEach(function(u){stats.push(u.name+' '+u.minutes+' 分钟');});
  asideHtml+='<div class="meta">'+stats.map(function(v){return '<span>'+esc(v)+'</span>';}).join('')+'</div><div class="sec">'+renderCharts(d)+'</div>';

  if(a.themes&&a.themes.length){
    asideHtml+='<div class="sec"><div class="sec-head"><h2>今日主题</h2></div><div class="themes">';
    a.themes.forEach(function(t){
      asideHtml+='<div class="theme"><div class="t">'+esc(t.name||"未命名")+'</div>';
      if(t.items&&t.items.length) asideHtml+='<div class="items">'+esc(t.items.join("、"))+'</div>';
      if(t.insight) asideHtml+='<div class="ins">'+esc(t.insight)+'</div>';
      asideHtml+='</div>';
    });
    asideHtml+='</div></div>';
  }

  if(a.insights&&a.insights.length){
    asideHtml+='<div class="sec"><div class="sec-head"><h2>收获与提醒</h2></div><div class="prose"><div class="insights">';
    a.insights.forEach(function(i){
      asideHtml+='<div class="insight"><span class="pill">'+esc(i.type||"记录")+'</span>'+
        '<span class="tx">'+esc(i.text||"")+'</span></div>';
    });
    asideHtml+='</div></div></div>';
  }

  $("report").innerHTML=screeningHtml(items,picks)+(items.length||a.overview_md?'<details id="briefAnalysis"><summary>完整分析与统计</summary>'+mainHtml+asideHtml+'</details>':'')+
    '<div id="itemsSec">'+itemsSectionHtml(d)+'</div>';
  if(picks.length) screenItem(items,picks[0].index);
  ecSweep();
  var analysis=$('briefAnalysis');
  if(analysis) analysis.addEventListener('toggle',function(){
    if(!this.open||!this.isConnected) return;
    mountDailyCharts(s);
  });
}
function mountDailyCharts(s){
  var hourly=s.hourly_distribution||{}, slots=[];
  for(var h=0;h<24;h++){var k=(h<10?"0"+h:h)+":00";slots.push({k:k,v:hourly[k]||0});}
  ecMountHourly($("ecHourly"), slots);
  var mix=s.evidence_mix||{}, c=ecColors(), evCol={strong:c.ok,medium:c.warn,weak:c.accent,unknown:c.muted};
  var evItems=Object.keys(mix).map(function(k){
    return {label:(EV[k]&&EV[k][0])||k, val:mix[k], color:evCol[k]||c.muted};
  });
  if(evItems.length) ecMountDonut($("ecEvidence"), evItems);
}

/* 单条视频总结 + 筛选标签：单独渲染，筛选时只重绘这一块 */
function itemsSectionHtml(d){
  var items=(d&&d.items)||[];
  var html='';

  // ---- 主题筛选
  var domainsSeen=Object.create(null), topicsSeen=Object.create(null);
  items.forEach(function(it){
    if(it.domain&&it.domain_label) (domainsSeen[it.domain]=domainsSeen[it.domain]||{label:it.domain_label,color:it.domain_color,count:0}).count++;
    (it.topics||[]).forEach(function(t){ topicsSeen[t]=(topicsSeen[t]||0)+1; });
  });
  if(S.filter.domain && !domainsSeen[S.filter.domain]) S.filter.domain="";
  if(S.filter.topic && !topicsSeen[S.filter.topic]) S.filter.topic="";
  var filters=[
    {id:'unfinished',name:'未看完',match:function(it){return Number.isFinite(it.duration_minutes)&&it.duration_minutes>0&&Number.isFinite(it.completion)&&it.completion>0&&it.completion<1;}},
    {id:'pending',name:'未总结',match:function(it){return it.status!=='done'||!!it.error;}}
  ];
  var mode=filters.find(function(f){return f.id===S.filter.mode;});
  var shown=items.filter(function(it){
    if(mode&&!mode.match(it)) return false;
    if(S.filter.domain && it.domain!==S.filter.domain) return false;
    if(S.filter.topic && (it.topics||[]).indexOf(S.filter.topic)<0) return false;
    return true;
  });

  html+='<div class="sec"><div class="sec-head"><h2>'+(mode?mode.name:'全部视频')+'</h2>'+
    '<span class="sub">共 '+items.length+' 条'+
    ((mode||S.filter.domain||S.filter.topic)?(' · 命中 '+shown.length+' 条'):'')+'</span></div>';

  if(items.length){
    html+='<div class="filterbar" aria-label="筛选观看记录">'+
      '<button type="button" class="fchip'+(mode||S.filter.domain||S.filter.topic?'':' on')+'" data-fd="">全部</button>';
    filters.forEach(function(f){
      var n=items.filter(f.match).length;
      if(n||mode===f) html+='<button type="button" class="fchip'+(mode===f?' on':'')+'" data-mode="'+f.id+'" aria-pressed="'+(mode===f)+'">'+f.name+' <b>'+n+'</b></button>';
    });
    Object.keys(domainsSeen).forEach(function(k){
      var d=domainsSeen[k];
      html+='<button type="button" class="fchip'+(S.filter.domain===k?' on':'')+'" data-fd="'+esc(k)+'">'+
        '<span class="dot" style="display:inline-block;width:7px;height:7px;border-radius:50%;margin-right:5px;background:'+
        (/^#[a-f0-9]{6}$/i.test(d.color)?d.color:'var(--muted)')+'"></span>'+esc(d.label)+' <b style="opacity:.6">'+d.count+'</b></button>';
    });
    if(S.filter.topic){
      html+='<button type="button" class="fchip on" data-ft="">细分主题：'+esc(S.filter.topic)+' ✕</button>';
    }
    html+='</div>';
  }

  if(!shown.length){
    if(items.length){
      html+='<div class="empty">没有符合筛选条件的视频。</div>';
    }else{
      html+='<div class="empty">这一天还没有记录。<br><br>'+
        '<button id="btnFetchThis" class="primary"'+(job.running?' disabled':'')+'>生成 '+esc(d.date)+' 这一天</button>'+
        '<div class="muted" style="margin-top:10px;font-size:12px">'+
        '会去 B 站拉取该日期的观看记录，然后逐条总结</div></div>';
    }
  }
  shown.forEach(function(it,i){
    var videoUrl=safeUrl(it.url),line=briefLine(it);
    html+='<article class="item brief-item" tabindex="-1" id="daily-item-'+i+'">';
    html+='<div class="head">'+briefCover(it,i);
    html+='<div style="flex:1;min-width:0">';
    html+='<h3><span class="idx">'+(i+1)+'</span>'+
      (videoUrl?'<a href="'+esc(videoUrl)+'" target="_blank" rel="noopener">'+esc(it.title)+'</a>':esc(it.title))+'</h3>';
    if(line) html+='<div class="brief-line">'+esc(line)+'</div>';
    html+='<div class="meta"><span>'+esc(it.up||'—')+'</span><span>'+esc(it.watched_at)+'</span><span>看了 '+esc(String(it.watch_minutes||0))+' 分钟</span>';
    if(it.status==='failed'||it.error) html+='<b class="brief-warning">总结未完成</b>';
    else if(it.status!=='done') html+='<b class="brief-warning">未总结</b>';
    else if(!['strong','medium'].includes(it.evidence)) html+='<b class="brief-warning">'+(it.evidence==='weak'?'仅依据标题和简介':'依据未标明')+'</b>';
    if(it.ads&&it.ads.length) html+='<b class="brief-warning">含推广</b>';
    html+='</div></div></div><details class="brief-detail"><summary><span>查看详情</span></summary>';
    html+=videoDetails(it,false)+'</details></article>';
  });
  return html+'</div>';
}

function videoDetails(it,reading){
    var html='',ev=EV[it.evidence]||EV.unknown;
    if(/^asr/.test(it.transcript_source)) ev=[speechLabel(it.transcript_source)+(it.has_frames?' + 画面':''),ev[1]];
    var m=[];
    if(it.completion) m.push('<span>完播 '+Math.round(it.completion*100)+"%</span>");
    if(it.quality_score!=null){
      var dTip="";
      if(it.density && it.density.breakdown){
        var bd=it.density.breakdown;
        dTip=' title="'+esc(
          "混合评分（本地 "+it.density.local_score+" · 模型 "+(it.density.llm_score!=null?it.density.llm_score:"—")+
          "）｜信息熵 "+bd.entropy+" · 实体 "+bd.entity+" · 结构 "+bd.structure+" · 纯净 "+bd.clean
        )+'"';
      }
      m.push("<span"+dTip+">信息密度 "+esc(String(it.quality_score))+"/10</span>");
    }
    html+='<div class="meta">'+m.join("")+
      '<span class="badge '+ev[1]+'">'+esc(ev[0])+'</span></div>';
    html+='<div class="brief-body">';
    if(it.key_points&&it.key_points.length){
      html+='<h4>核心要点</h4><ul>'+it.key_points.map(function(p){return '<li>'+esc(p)+'</li>';}).join('')+'</ul>';
    }
    if(it.summary) html+='<h4>详细总结</h4><div class="prose">'+md(it.summary)+'</div>';
    if(it.episodes){
      html+='<div class="warn okbox"><strong>系列 '+it.episodes+' 集</strong><ul>';
      (it.series_titles||[]).forEach(function(x){html+="<li>"+esc(x)+"</li>";});
      html+='</ul></div>';
    }
    if(it.chapters&&it.chapters.length){
      html+='<h4>章节</h4><ul>';
      var base=safeUrl(it.url);
      it.chapters.forEach(function(ch){
        var link=null;
        if(base&&Number.isFinite(ch.start)&&ch.start>=0){try{link=new URL(base);}catch(ignore){}}
        if(link) link.searchParams.set('t',String(Math.floor(ch.start)));
        var label=esc(ch.label||'')+' '+esc(ch.title||'');
        html+='<li>'+(link?'<a href="'+esc(link.href)+'" target="_blank" rel="noopener">'+label+'</a>':label)+'</li>';
      });
      html+='</ul>';
    }
    if(it.action_items&&it.action_items.length){
      html+='<div class="warn okbox"><strong>可以去做</strong><ul>';
      it.action_items.forEach(function(p){html+="<li>"+esc(p)+"</li>";});
      html+='</ul></div>';
    }
    if(it.ads&&it.ads.length){
      html+='<div class="warn">⚠️ 含推广段落：'+it.ads.map(function(ad){
        return esc((ad.ts||"")+" "+(ad.why||""));}).join("；")+'</div>';
    }
    if(it.status==="failed"||it.error) html+='<div class="warn">总结未完成：'+esc(it.error||"未知原因")+'</div>';
    if(!reading&&(it.domain_label||(it.topics&&it.topics.length))){
      html+='<div class="theme-line">';
      if(it.domain_label){
        html+='<span class="theme-chip" data-fd="'+esc(it.domain)+'">'+
          '<span class="dot" style="background:'+esc(it.domain_color||'var(--muted)')+'"></span>'+
          esc(it.domain_label)+'</span>';
      }
      if(it.format_label) html+='<span class="theme-chip" title="内容形态">'+esc(it.format_label)+'</span>';
      if(it.intent_label) html+='<span class="theme-chip" title="观看用途">'+esc(it.intent_label)+'</span>';
      (it.topics||[]).forEach(function(t){
        html+='<span class="theme-chip" data-ft="'+esc(t)+'">#'+esc(t)+'</span>';
      });
      html+='</div>';
    }
    if(it.tags&&it.tags.length){
      html+='<div class="tags">'+it.tags.map(function(t){return '<span class="tag">'+esc(t)+'</span>';}).join("")+'</div>';
    }
    html+='<div class="item-actions"><button type="button" aria-haspopup="dialog" data-tr="'+esc(it.bvid)+'">'+(/^asr/.test(it.transcript_source)?'查看转写原文':'查看字幕原文')+'</button>'+
      '<span class="badge">'+(it.transcript_chars||0)+' 字 · '+esc(speechLabel(it.transcript_source))+'</span>'+
      (it.transcript_notes?'<span class="muted" style="font-size:11.5px">'+esc(it.transcript_notes)+'</span>':'')+
      '</div></div>';
    return html;
}

/* ---------------- 趋势 ---------------- */
var TREND = { data: [], heat: [], heatNote: "", heatError: "", request: 0, metric: "minutes", range: "7d", customFrom: "", customTo: "", stats: null };

/* 顶部统计区间：预设 + 自定义，统一换算成闭区间日期 */
function trendRangeDates(key){
  var today = S.today || fmtDay(new Date());
  function shift(base, days){
    var d = new Date(base + "T00:00:00");
    d.setDate(d.getDate() + days);
    return fmtDay(d);
  }
  if (key === "today") return [today, today];
  if (key === "24h")   return [shift(today, -1), today];
  if (key === "7d")    return [shift(today, -6), today];
  if (key === "14d")   return [shift(today, -13), today];
  if (key === "30d")   return [shift(today, -29), today];
  if (key === "90d")   return [shift(today, -89), today];
  if (key === "all") {
    var all = ((S.state && S.state.dates) || []).map(function (x) { return x.date; }).sort();
    return all.length ? [all[0], today] : [today, today];
  }
  var a = TREND.customFrom || today, b = TREND.customTo || today;
  return a <= b ? [a, b] : [b, a];
}

var RANGE_LABEL = { "7d": "近 7 天", "14d": "近 14 天", "30d": "近 30 天", "90d": "近 90 天", all: "全部", custom: "自定义区间" };

function trendRangeBar(){
  var presets = ["7d", "14d", "30d", "90d", "all"];
  var html = '<div class="rangebar" style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;margin-bottom:14px">';
  html += '<div class="set-tabs" style="padding:3px">';
  presets.forEach(function (k) {
    html += '<button type="button" class="set-tab rbtn' + (TREND.range === k ? " on" : "") +
      '" data-range="' + k + '" style="padding:5px 12px;font-size:12.5px">' + RANGE_LABEL[k] + "</button>";
  });
  html += '</div>';
  var cText = RANGE_LABEL.custom;
  if (TREND.customFrom && TREND.customTo) {
    cText = TREND.customFrom.slice(5) + " ~ " + TREND.customTo.slice(5);
    if (TREND.customFrom.slice(0, 4) !== TREND.customTo.slice(0, 4)) {
      cText = TREND.customFrom + " ~ " + TREND.customTo;
    }
  }
  html += '<button type="button" class="rbtn' + (TREND.range === "custom" ? " on" : "") +
    '" data-range="custom" style="height:32px;padding:0 12px;font-size:12.5px">' +
    '<svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="16" rx="2"/><path d="M8 3v4M16 3v4M3 11h18"/></svg> ' +
    cText + '</button>';
  html += '<span class="rangelabel muted" id="rangeLabel" style="margin-left:auto;font-size:12px;font-family:var(--mono)"></span></div>';
  return html;
}

function loadTrendStats(){
  var r = trendRangeDates(TREND.range);
  var url = "./api/stats?from=" + encodeURIComponent(r[0]) + "&to=" + encodeURIComponent(r[1]);
  // 热力图固定看最近一年；每次加载都重新请求，避免停在旧数据上。
  var today = S.today || r[1];
  var yearAgo = new Date(today + "T00:00:00");
  yearAgo.setDate(yearAgo.getDate() - 370);
  var heatUrl = "./api/stats?from=" + fmtDay(yearAgo) + "&to=" + encodeURIComponent(today);
  var epoch = ++TREND.request;
  TREND.heatError = "";
  var hnote = $("trendHeatNote");
  if (hnote) { hnote.hidden = true; hnote.textContent = ""; }
  $("trendStats").innerHTML = '<div class="prose muted">加载中…</div>';
  Promise.all([
    api(url),
    api(heatUrl).catch(function (e) { return { error: e }; })
  ]).then(function (res) {
    if (epoch !== TREND.request) return;
    TREND.stats = res[0];
    TREND.data = (res[0].dates || []);
    TREND.heat = res[1].dates || [];
    TREND.heatError = res[1].error ? (res[1].error.message || "请求失败") : "";
    renderTrendBody();
    if (TREND.heatError) {
      var note = $("trendHeatNote");
      if (note) { note.hidden = false; note.textContent = "全年热力图加载失败：" + TREND.heatError; }
    }
  }).catch(function (e) {
    if (epoch !== TREND.request) return;
    $("trendStats").innerHTML = '<div class="prose muted">统计加载失败：' + esc(e.message) + "</div>";
  });
}

/* 趋势页用：返回展示用字符串（Hero 用的是 fmtDur，返回 {v,u}，两者不能同名） */
function fmtDurText(mins){
  var m = Math.round(mins || 0);
  if (m < 60) return m + " 分钟";
  var h = Math.floor(m / 60), rest = m % 60;
  return rest ? (h + " 小时 " + rest + " 分") : (h + " 小时");
}

function weekdayOf(dateStr){
  var d = new Date(dateStr + "T00:00:00");
  return (d.getDay() + 6) % 7;   // 0 = 周一
}

/* 统计卡片 */
function trendKpis(data, summary){
  var days = (summary && summary.days_with_data) || data.length;
  var total = (summary && summary.minutes) || data.reduce(function(s, d){ return s + (d.minutes || 0); }, 0);
  var peak = data.reduce(function(m, d){ return Math.max(m, d.minutes || 0); }, 0);
  var avg = days ? total / days : 0;
  var card = function(label, value, hint){
    return '<div class="kpi"><div class="kpi-label">' + label + '</div>' +
      '<div class="kpi-value">' + value + '</div>' +
      '<div class="kpi-hint">' + hint + '</div></div>';
  };
  return '<div class="kpi-row">' +
    card("有记录天数", days + " 天", "所选区间内") +
    card("总时长", fmtDurText(total), "所选区间合计") +
    card("日均", fmtDurText(avg), "按有记录的日子平均") +
    card("单日峰值", fmtDurText(peak), "最高的一天") +
    '</div>';
}

/* 主图：ECharts 面积线图（当日 + 7 日均线），由 renderTrendBody 挂载到 #ecTrend */
function trendPanelHtml(metric, first, last){
  return '<div class="panel trend-panel">' +
    '<div class="trend-head">' +
      '<div class="trend-tabs">' +
        '<button type="button" class="ttab' + (metric === "minutes" ? " on" : "") + '" data-metric="minutes">观看时长</button>' +
        '<button type="button" class="ttab' + (metric === "videos" ? " on" : "") + '" data-metric="videos">观看条数</button>' +
      '</div>' +
      '<div class="trend-legend"><i class="lg-line"></i>当日<i class="lg-ma"></i>7 日均线</div>' +
    '</div>' +
    '<div class="trendchart"><div id="ecTrend" style="width:100%;height:260px"></div></div>' +
    '<div class="trend-axis"><span>' + esc(first) + '</span><span>' + esc(last) + '</span></div>' +
  '</div>';
}

/* 铺满宽度的热力图：列=周，行=周一到周日，悬停看当天明细 */
function fmtDay(d){
  return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
}

function trendHeatmap(data){
  var byDate = {};
  data.forEach(function(d){ if (d && d.date) byDate[d.date] = d; });
  // 若全年数据里没有当天但当前区间有记录，用区间数据补齐，避免补不到最后一列。
  var fallbackData = [];
  if (S.today && byDate[S.today] === undefined) {
    fallbackData = (TREND.data || []).filter(function(x){ return x && x.date === S.today; });
    if (fallbackData.length) byDate[S.today] = fallbackData[0];
  }
  var heatData = Object.keys(byDate).map(function(k){ return byDate[k]; });
  // 热力图总是以服务器时区的「今天」为最后一列。数据里的日期可能来自更早的查询，
  // 若只按数据最大值收尾，当天有记录却因热力图未刷新时会显示成无记录。
  var endStr = (S.today && S.today) || (heatData.length ? heatData[heatData.length - 1].date : fmtDay(new Date()));
  var end = new Date(endStr + "T00:00:00");
  var endWd = (end.getDay() + 6) % 7;                 // 0 = 周一
  var last = new Date(end.getTime() + (6 - endWd) * 86400000);   // 本周周日
  var WEEKS = 53;   // 一年视图，格子接近正方形并铺满宽度
  var first = new Date(last.getTime() - (WEEKS * 7 - 1) * 86400000);
  var max = heatData.reduce(function(m, d){ return Math.max(m, Number(d.minutes || 0)); }, 0) || 1;
  var fallbackToday = (fallbackData.length && fallbackData.length === 1) ? fallbackData[0] : null;
  if (fallbackToday) max = Math.max(max, Number(fallbackToday.minutes || 0)) || 1;

  var cells = [], months = [], prevMonth = -1;
  for (var w = 0; w < WEEKS; w++) {
    var label = "";
    for (var d = 0; d < 7; d++) {
      var cur = new Date(first.getTime() + (w * 7 + d) * 86400000);
      if (d === 0) {
        var mo = cur.getMonth();
        if (mo !== prevMonth) { label = (mo + 1) + " 月"; prevMonth = mo; }
      }
      var key = fmtDay(cur);
      var rec = byDate[key];
      var lvl = rec ? Math.min(4, Math.max(1, Math.ceil((rec.minutes || 0) / max * 4))) : 0;
      cells.push({ date: key, rec: rec, lvl: lvl, future: key > (S.today || key) });
    }
    months.push(label);
  }

  var grid = cells.map(function(c){
    var cls = "hmx-cell lv" + c.lvl + (c.rec ? " has" : "") + (c.future ? " future" : "");
    return '<i class="' + cls + '" data-date="' + c.date + '"></i>';
  }).join("");

  var monthRow = months.map(function(m){ return '<span>' + esc(m) + '</span>'; }).join("");

  return '<div class="sec-head" style="margin-top:26px"><h2>热力图</h2>' +
    '<span class="sub">最近 ' + WEEKS + ' 周（固定看全年，不随上方区间变化），悬停看当天明细</span>' +
    '<span class="sub" id="trendHeatNote" role="status" hidden></span></div>' +
    '<div class="hmx">' +
      '<div class="hmx-body">' +
        '<div class="hmx-wd"><span>周一</span><span></span><span>周三</span><span></span><span>周五</span><span></span><span>周日</span></div>' +
        '<div class="hmx-main">' +
          '<div class="hmx-months">' + monthRow + '</div>' +
          '<div class="hmx-grid" id="hmxGrid">' + grid + '</div>' +
        '</div>' +
      '</div>' +
      '<div class="hmx-legend"><span id="hmxDrag" class="hmx-drag" hidden>↔ 可左右拖动</span><span>少</span><i class="lv0"></i><i class="lv1"></i><i class="lv2"></i><i class="lv3"></i><i class="lv4"></i><span>多</span></div>' +
    '</div>' +
    '<div class="hmtip" id="hmTip" hidden></div>';
}

/* 按容器宽度算格子大小：能放下就缩放，放不下就保持最小尺寸并可横向拖动 */
function layoutHeatmap(){
  var grid = $("hmxGrid");
  if (!grid) return;
  var main = grid.closest(".hmx-main");
  var months = main ? main.querySelector(".hmx-months") : null;
  var wd = document.querySelector(".hmx-wd");
  if (!main) return;
  var cells = grid.querySelectorAll(".hmx-cell").length;
  if (!cells) return;
  var weeks = Math.ceil(cells / 7);
  var gap = 3;
  var avail = main.clientWidth;
  var cell = (avail - gap * (weeks - 1)) / weeks;   // 不取整，保证正好铺满
  cell = Math.max(9, Math.min(18, cell));
  var total = cell * weeks + gap * (weeks - 1);
  grid.style.gridAutoColumns = cell.toFixed(2) + "px";
  grid.style.gridTemplateRows = "repeat(7," + cell.toFixed(2) + "px)";
  grid.style.width = total + "px";
  if (months) {
    months.style.gridAutoColumns = cell.toFixed(2) + "px";
    months.style.width = total + "px";
  }
  if (wd) wd.style.height = (cell * 7 + gap * 6).toFixed(2) + "px";
  var overflow = total > avail + 1;
  main.classList.toggle("scrollable", overflow);
  if ($("hmxDrag")) $("hmxDrag").hidden = !overflow;
  if (overflow) main.scrollLeft = total - avail;   // 默认停在最新一端
}

/* 热力图悬停：日期 + 条数 + 总时长 */
function bindHeatmap(){
  var tip = $("hmTip");
  var grid = $("hmxGrid");
  if (!tip || !grid) return;
  var byDate = {};
  (TREND.heat.length || TREND.heatError ? TREND.heat : TREND.data).forEach(function(d){ if (d && d.date) byDate[d.date] = d; });
  if (S.today && byDate[S.today] === undefined) {
    var fb = (TREND.data || []).filter(function(x){ return x && x.date === S.today; });
    if (fb.length) byDate[S.today] = fb[0];
  }

  function show(cell, ev){
    var key = cell.dataset.date;
    var rec = byDate[key];
    var dt = new Date(key + "T00:00:00");
    var names = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"];
    var head = dt.getFullYear() + " 年 " + (dt.getMonth() + 1) + " 月 " + dt.getDate() + " 日 " + names[(dt.getDay() + 6) % 7];
    var body = rec
      ? '<div class="tctip-row"><span>视频</span><span>' + rec.videos + ' 条</span></div>' +
        '<div class="tctip-row"><span>总时长</span><span>' + fmtDurText(rec.minutes) + '</span></div>'
      : '<div class="tctip-row"><span>视频</span><span>无记录</span></div>';
    tip.innerHTML = '<b>' + head + '</b>' + body;
    tip.hidden = false;
    move(ev);
  }
  function move(ev){
    var x = ev.clientX, y = ev.clientY;
    var w = tip.offsetWidth, h = tip.offsetHeight;
    var left = Math.min(x + 14, window.innerWidth - w - 8);
    var top = y - h - 10;
    if (top < 8) top = y + 16;
    tip.style.left = Math.max(8, left) + "px";
    tip.style.top = top + "px";
  }

  grid.querySelectorAll(".hmx-cell").forEach(function(cell){
    cell.addEventListener("mouseenter", function(ev){ show(cell, ev); });
    cell.addEventListener("mousemove", move);
    cell.addEventListener("mouseleave", function(){ tip.hidden = true; });
    if (cell.classList.contains("has")) {
      cell.addEventListener("click", function(){ jumpToDate(cell.dataset.date); });
    }
  });
}

function trendTable(list){
  var max = list.reduce(function(m, d){ return Math.max(m, d.minutes || 0); }, 0) || 1;
  var html = '<div class="sec-head" style="margin-top:26px"><h2>每日明细</h2>' +
    '<span class="sub">点日期看当天日报</span></div><div class="prose"><table><tr>' +
    '<th>日期</th><th>条数</th><th>时长</th><th style="width:34%">占比</th><th>已总结</th></tr>';
  list.forEach(function(d){
    var pct = Math.max(2, Math.round((d.minutes || 0) / max * 100));
    html += '<tr class="trow" data-date="' + esc(d.date) + '" style="cursor:pointer">' +
      '<td>' + esc(d.date) + '</td><td>' + d.videos + '</td><td>' + fmtDurText(d.minutes) + '</td>' +
      '<td><div class="tbar"><i style="width:' + pct + '%"></i></div></td>' +
      '<td>' + d.summarized + '</td></tr>';
  });
  return html + '</table></div>';
}


function jumpToDate(date){
  if (!date) return;
  S.currentDate = date;
  if ($("dateBtnText")) $("dateBtnText").textContent = date;
  switchView("report");
  loadDigest(date);
}

function renderTrend(){
  var html = '<div class="sec">' +
    '<div class="sec-head"><h2>观看统计</h2>' +
    '<span class="sub">先选区间，下面的指标与曲线按它统计；热力图固定看全年</span></div>' +
    '<div id="trendRangeBar">' + trendRangeBar() + '</div>' +
    '<div id="trendStats"><div class="prose muted">加载中…</div></div>' +
    '</div>';
  $("trend").innerHTML = html;
  bindRangeBar();
  loadTrendStats();
}

function bindRangeBar(){
  document.querySelectorAll("#trend .rbtn").forEach(function(btn){
    btn.addEventListener("click", function(e){
      if (btn.dataset.range === "custom") {
        e.stopPropagation();
        openStatRange(btn);
        return;
      }
      TREND.range = btn.dataset.range;
      document.querySelectorAll("#trend .rbtn").forEach(function(b){
        b.classList.toggle("on", b.dataset.range === TREND.range);
      });
      loadTrendStats();
    });
  });
}

/* ---------- 自定义区间日历 ---------- */
var SR = { y: 0, m: 0, clicks: [], anchor: null };

function srKey(y, m, d) {
  return y + "-" + String(m + 1).padStart(2, "0") + "-" + String(d).padStart(2, "0");
}

function srRange() {
  if (!SR.clicks.length) return [null, null];
  var a = SR.clicks[0], b = SR.clicks[SR.clicks.length - 1];
  return a <= b ? [a, b] : [b, a];
}

function srRender() {
  $("srTitle").textContent = SR.y + "年" + (SR.m + 1) + "月";
  var first = new Date(SR.y, SR.m, 1);
  var offset = (first.getDay() + 6) % 7;
  var days = new Date(SR.y, SR.m + 1, 0).getDate();
  var r = srRange(), a = r[0], b = r[1];
  var hasData = {};
  ((S.state && S.state.dates) || []).forEach(function (d) { hasData[d.date] = true; });

  var html = "";
  for (var i = 0; i < offset; i++) html += '<span class="rp-day muted"></span>';
  for (var d = 1; d <= days; d++) {
    var k = srKey(SR.y, SR.m, d);
    var cls = "rp-day";
    var future = k > S.today;
    if (a && b && k > a && k < b) cls += " inrange";
    if (k === a || k === b) cls += " edge";
    if (k === S.today) cls += " today";
    if (hasData[k]) cls += " has-digest";
    if (future) cls += " disabled";
    html += '<button type="button" class="' + cls + '" data-sday="' + k + '"' +
      (future ? " disabled" : "") + ">" + d + "</button>";
  }
  $("srGrid").innerHTML = html;
  $("srHint").textContent = (a && b)
    ? a + " ~ " + b
    : (a ? "再点一天作为结束" : "先点开始，再点结束");
}

function openStatRange(anchorEl) {
  var pop = $("statRangePop");
  if (!pop) return;
  if (!pop.hidden) { pop.hidden = true; return; }
  SR.anchor = anchorEl;
  SR.clicks = (TREND.customFrom && TREND.customTo) ? [TREND.customFrom, TREND.customTo] : [];
  var base = new Date((SR.clicks.length ? SR.clicks[SR.clicks.length - 1] : S.today) + "T00:00:00");
  SR.y = base.getFullYear();
  SR.m = base.getMonth();
  pop.hidden = false;
  srRender();
  var r = anchorEl.getBoundingClientRect();
  var w = pop.offsetWidth || 308;
  var h = pop.offsetHeight || 360;
  // 右对齐按钮，弹窗不会盖住按钮本身
  var left = Math.min(r.right - w, window.innerWidth - w - 12);
  var top = r.bottom + 8;
  if (top + h > window.innerHeight - 12 && r.top - h - 8 > 12) top = r.top - h - 8;
  pop.style.left = Math.max(12, left) + "px";
  pop.style.top = Math.max(12, top) + "px";
}

function srPick(k) {
  if (k > S.today) return;
  SR.clicks.push(k);
  if (SR.clicks.length > 2) SR.clicks.shift();
  srRender();
  if (SR.clicks.length === 2) {
    var r = srRange();
    TREND.customFrom = r[0];
    TREND.customTo = r[1];
    TREND.range = "custom";
    $("statRangePop").hidden = true;
    renderTrend();
  }
}

/* 趋势页补充维度：周几观看规律 + 峰值与习惯洞察（纯前端基于区间数据计算） */
function trendInsightsRow(data){
  var peak=null, wdWork=0, wdWorkN=0, wdEnd=0, wdEndN=0;
  var datesSet={};
  data.forEach(function(it){
    var m=Number(it.minutes||0);
    datesSet[it.date]=true;
    if(!peak || m>Number(peak.minutes||0)) peak=it;
    var dt=new Date(it.date+"T00:00:00");
    var idx=(dt.getDay()+6)%7;
    if(idx<5){wdWork+=m; wdWorkN++;} else {wdEnd+=m; wdEndN++;}
  });
  // 周几观看规律已改由 ECharts（#ecWeekday）绘制，这里不再拼 HTML 柱条

  // 最长连续记录天数
  var sorted=Object.keys(datesSet).sort();
  var maxStreak=0, cur=0, prev=null;
  sorted.forEach(function(ds){
    var t=new Date(ds+"T00:00:00").getTime();
    if(prev!==null && Math.round((t-prev)/86400000)===1) cur++; else cur=1;
    if(cur>maxStreak) maxStreak=cur;
    prev=t;
  });
  var workAvg=wdWorkN?Math.round(wdWork/wdWorkN):0;
  var endAvg=wdEndN?Math.round(wdEnd/wdEndN):0;
  var hi='<div class="kv"><span>峰值观看日</span><b>'+
    (peak?('<a href="#" class="trow" data-date="'+esc(peak.date)+'" style="text-decoration:none;color:var(--accent)">'+esc(peak.date)+'</a> · '+Math.round(peak.minutes||0)+' 分钟'):'—')+'</b></div>'+
    '<div class="kv"><span>最长连续记录</span><b>'+maxStreak+' 天</b></div>'+
    '<div class="kv"><span>工作日日均</span><b>'+workAvg+' 分钟</b></div>'+
    '<div class="kv"><span>周末日均</span><b>'+endAvg+' 分钟</b></div>';

  return '<div class="grid-3" style="margin-top:16px">'+
    '<div class="panel"><h3>周几观看规律 <span class="muted" style="font-weight:400;font-size:11.5px">日均分钟（红=周末）</span></h3>'+
    '<div id="ecWeekday" style="width:100%;height:165px"></div></div>'+
    '<div class="panel"><h3>区间亮点与节奏</h3>'+hi+'</div>'+
    '</div>';
}

/* 只重绘统计主体，顶部区间按钮保持不动 */
function renderTrendBody(){
  var d = TREND.stats || {};
  var data = TREND.data || [];
  var box = $("trendStats");
  if (!box) return;

  var label = $("rangeLabel");
  if (label) {
    label.textContent = d.date_from
      ? d.date_from + " → " + d.date_to + " · " + (d.days_with_data || 0) + " 天有记录"
      : "";
  }

  if (!data.length) {
    box.innerHTML = '<div class="prose muted">这个区间还没有观看记录。换个区间，或先跑一次「生成」。</div>';
    return;
  }

  var html = trendKpis(data, d);
  if (data.length >= 3) {
    html += trendPanelHtml(TREND.metric === "videos" ? "videos" : "minutes",
      data[0].date, data[data.length - 1].date);
  } else {
    html += '<div class="prose" style="margin-top:14px"><p class="muted" style="margin:0">' +
      '这个区间只有 <b>' + data.length + '</b> 天数据，画曲线会失真。' +
      '换成 7 天或 30 天看看。</p></div>';
  }
  html += trendInsightsRow(data);
  html += trendHeatmap(TREND.heat.length || TREND.heatError ? TREND.heat : data) + trendTable(data.slice().reverse());
  box.innerHTML = html;

  // 旧的图表容器已随 innerHTML 一起移除：先把这些实例 dispose 掉再挂新的
  ecSweep();
  if (data.length >= 3) {
    ecMountTrend($("ecTrend"), data);
  }
  var ew = $("ecWeekday");
  if (ew && window.echarts) {
    var ws=[0,0,0,0,0,0,0], wc=[0,0,0,0,0,0,0];
    data.forEach(function(it){
      var idx=(new Date(it.date+"T00:00:00").getDay()+6)%7;
      ws[idx]+=Number(it.minutes||0); wc[idx]++;
    });
    ecMountWeekday(ew, ["周一","周二","周三","周四","周五","周六","周日"],
      ws.map(function(s,i){ return wc[i]?Math.round(s/wc[i]):0; }));
  }
  bindHeatmap();
  layoutHeatmap();
  var hmNode = $("trendHeatNote");
  if (hmNode && TREND.heatError) {
    hmNode.hidden = false;
    hmNode.textContent = "全年热力图加载失败：" + TREND.heatError;
  }

  document.querySelectorAll("#trend .ttab").forEach(function(btn){
    btn.addEventListener("click", function(){
      TREND.metric = btn.dataset.metric;
      renderTrendBody();
    });
  });
  document.querySelectorAll("#trend .hm-cell.has, #trend .trow").forEach(function(el){
    el.addEventListener("click", function(){ jumpToDate(el.dataset.date); });
  });
}

/* ---------------- 画像 ---------------- */
var DONUT_PAL = ["var(--accent)", "#3b82f6", "#10b981", "#f59e0b", "#8b5cf6", "#64748b"];

function barList(buckets,opts){
  opts=opts||{};
  var max=Math.max.apply(null,buckets.map(function(b){return b.minutes||b.count||0;}))||1;
  var html='<div class="barlist">';
  buckets.forEach(function(b){
    var val=b.minutes||b.count||0;
    var pct=Math.max(2,val/max*100);
    var color=b.color||"var(--accent)";
    html+='<div class="bl-row"><div class="bl-name" title="'+esc(b.label)+'">'+esc(b.label)+'</div>'+
      '<div class="bl-track"><i style="width:'+pct+'%;background:'+color+'"></i></div>'+
      '<div class="bl-val">'+Math.round((b.share||0)*100)+'%</div></div>';
  });
  if(!buckets.length) html+='<div class="muted" style="font-size:13px">暂无数据</div>';
  html+='</div>';
  return html;
}

function renderProfile(){
  $("profile").innerHTML='<div class="empty">加载中…</div>';
  api("./api/profile?days=30").then(function(p){
    S.profile=p;
    drawProfile(p);
  }).catch(function(e){
    $("profile").innerHTML='<div class="empty">画像加载失败：'+esc(e.message)+'</div>';
  });
}

function drawProfile(p){
    if(!p) return;
    var html='';
    var nDays=p.days_with_data||0;
    var coverTxt = nDays===0 ? "暂无记录"
      : (nDays===1 ? "仅 1 天有记录（"+esc(p.first_date||"")+"）"
        : nDays+" 天有记录（"+esc(p.first_date)+" ~ "+esc(p.last_date)+"）");
    html+='<div class="profile-hero fade"><h2>你的观看画像</h2>'+
      '<div class="sub">'+coverTxt+' · 统计窗口 '+p.days+' 天 · '+
      p.videos+' 条视频 · 约 '+Math.round(p.minutes)+' 分钟'+
      (p.weight_mode==="count"?' ·（无观看时长，按条数计权）':'')+'</div>';
    if(nDays>0 && nDays<7){
      html+='<div class="warn" style="margin:0 0 12px">样本偏少：只有 '+nDays+
        ' 天数据，画像波动会很大，建议先积累一周再看趋势。</div>';
    }
    html+='<div class="prose" style="box-shadow:none;background:transparent;border:0;padding:0;backdrop-filter:none">'+
      md(p.narrative_md||"")+'</div>';

    if(p.learning_share||p.leisure_share){
      var lPct=Math.round((p.learning_share||0)*100), rPct=Math.round((p.leisure_share||0)*100);
      var lMin=Math.round((p.minutes||0)*(p.learning_share||0)), rMin=Math.round((p.minutes||0)*(p.leisure_share||0));
      var ratio=(p.leisure_share>0.01)?((p.learning_share/p.leisure_share).toFixed(1)+' : 1'):'纯学习';
      var mood=lPct>=65?'深度学习主导':(lPct>=40?'学玩均衡':'放松消遣主导');
      html+='<div style="margin-top:16px;padding-top:14px;border-top:1px solid var(--line-soft)">'+
        '<div style="display:flex;justify-content:space-between;align-items:baseline;gap:12px;flex-wrap:wrap;margin-bottom:8px">'+
        '<div><span style="font-size:18px;font-weight:750;color:var(--ok);font-variant-numeric:tabular-nums">'+lPct+'%</span>'+
        '<span class="muted" style="font-size:12px;margin-left:6px">学习侧 · 约 '+lMin+' 分钟</span></div>'+
        '<div class="badge" style="font-family:var(--mono)">'+mood+' · 学/玩比 '+ratio+'</div>'+
        '<div style="text-align:right"><span class="muted" style="font-size:12px;margin-right:6px">约 '+rMin+' 分钟 · 放松侧</span>'+
        '<span style="font-size:18px;font-weight:750;color:var(--accent);font-variant-numeric:tabular-nums">'+rPct+'%</span></div></div>'+
        '<div class="split" style="margin:0">'+
        '<i style="width:'+(p.learning_share*100).toFixed(1)+'%;background:var(--ok)"></i>'+
        '<i style="width:'+(p.leisure_share*100).toFixed(1)+'%;background:var(--accent)"></i>'+
        '</div></div>';
    }
    html+='</div>';

    var domTop=(p.by_domain||[]).slice(0,6);
    var intentItems=(p.by_intent||[]).filter(function(b){return (b.share||0)>=0.005;}).map(function(b){
      return {label:b.label,val:Math.round((b.share||0)*100),right:Math.round((b.share||0)*100)+'%',color:b.color};
    });
    var upList=(p.top_ups||[]).slice(0,6).map(function(u){
      return {label:u.name,val:Number(u.minutes||0),right:u.minutes+' 分'};
    });
    var topT=(p.top_topics||[]).slice().sort(function(a,b){return (b.count||0)-(a.count||0);}).slice(0,16);

    html+='<div class="profile-grid">';
    // 1. 领域兴趣雷达
    html+='<div class="panel"><h3>领域兴趣雷达</h3>'+
      (domTop.length>=3?'<div id="ecRadar" style="width:100%;height:200px;margin:auto 0"></div>':barList(p.by_domain.slice(0,8)))+'</div>';
    // 2. 观看用途
    html+='<div class="panel"><h3>观看用途</h3>'+
      '<div class="donut" style="gap:14px;margin:auto 0"><div id="ecIntent" style="width:132px;height:132px;flex:none"></div>'+
      '<div class="legend" style="flex:1;min-width:0">'+intentItems.map(function(it,i){
        var col=it.color||DONUT_PAL[i%DONUT_PAL.length];
        return '<div class="row"><span class="sw" style="background:'+col+'"></span>'+
          '<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(it.label)+'</span>'+
          '<span class="n">'+it.right+'</span></div>';
      }).join('')+'</div></div></div>';
    // 3. 投入最多的 UP
    if(upList.length){
      html+='<div class="panel"><h3>投入最多的 UP</h3>'+
        '<div class="donut" style="gap:14px;margin:auto 0"><div id="ecTopUps" style="width:132px;height:132px;flex:none"></div>'+
        '<div class="legend" style="flex:1;min-width:0">'+upList.map(function(u,i){
          var col=DONUT_PAL[i%DONUT_PAL.length];
          return '<div class="row"><span class="sw" style="background:'+col+'"></span>'+
            '<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">'+esc(u.label)+'</span>'+
            '<span class="n">'+u.right+'</span></div>';
        }).join('')+'</div></div></div>';
    }
    // 4. 内容形态
    html+='<div class="panel"><h3>内容形态</h3>'+barList(p.by_format.slice(0,6))+'</div>';
    // 5. 注意力深度
    html+='<div class="panel"><h3>注意力深度</h3>'+barList(p.by_depth)+'</div>';
    // 6. 常看的细分主题
    if(topT.length){
      html+='<div class="panel"><h3>常看的细分主题 <span class="muted" style="font-weight:400;font-size:11.5px">Top '+topT.length+'</span></h3><div class="tagcloud">';
      topT.forEach(function(t){ html+='<span>'+esc(t.topic)+'<b>'+t.count+'</b></span>'; });
      html+='</div></div>';
    }
    html+='</div>';

    if(p.trends&&p.trends.length){
      html+='<div class="sec"><div class="sec-head"><h2>最近的变化</h2>'+
        '<span class="sub">对比上一个 '+p.days+' 天</span></div><div class="prose">';
      p.trends.forEach(function(t){
        var up=t.direction==="up";
        html+='<div class="kv"><span>'+esc(t.label)+'</span>'+
          '<span><b class="'+(up?"trend-up":"trend-down")+'">'+(up?"↑":"↓")+' '+
          Math.abs(Math.round(t.delta*100))+' 个百分点</b>'+
          '<span class="muted"> · '+Math.round(t.previous*100)+'% → '+Math.round(t.recent*100)+'%</span></span></div>';
      });
      html+='</div></div>';
    }

    html+='<div class="sec"><div class="sec-head"><h2>标签体系</h2>'+
      '<span class="sub">所有视频都落在这套坐标里，才能跨天聚合</span></div><div class="prose">';
    html+='<p class="muted" style="font-size:13px">领域：'+
      p.vocab.domains.map(function(d){return esc(d.label);}).join(' · ')+'</p>';
    html+='<p class="muted" style="font-size:13px">形态：'+
      p.vocab.formats.map(function(d){return esc(d.label);}).join(' · ')+'</p>';
    html+='<p class="muted" style="font-size:13px">用途：'+
      p.vocab.intents.map(function(d){return esc(d.label);}).join(' · ')+'</p>';
    html+='</div></div>';

    $("profile").innerHTML=html;
    ecSweep();
    if(p.by_domain&&p.by_domain.length>=3){
      ecMountRadar($("ecRadar"), p.by_domain);
    }
    if(intentItems.length){
      ecMountDonut($("ecIntent"), intentItems, intentItems.length+' 类', '用途构成');
    }
    if(p.top_ups&&p.top_ups.length){
      var uData=p.top_ups.slice(0,6).map(function(u){return {label:u.name,val:Number(u.minutes||0)};});
      var uTot=Math.round(uData.reduce(function(s,x){return s+x.val;},0));
      ecMountDonut($("ecTopUps"), uData, uTot+' 分', 'Top '+uData.length);
    }
}

/* ---------------- 加载 ---------------- */
function renderDates(list, defaults){
  S.dates = list || [];
  S.today = (defaults && defaults.today) || "";
  if (!S.currentDate) {
    var yesterday = (defaults && defaults.yesterday) || "";
    var hasYesterday = list.some(function(d){ return d.date === yesterday; });
    S.currentDate = hasYesterday ? yesterday : (list.length ? list[0].date : (yesterday || S.today));
  }
  $("dateBtnText").textContent = S.currentDate || "选择日期";
}

/* ---------------- 单日切换日历 ---------------- */
var DP = { y: 0, m: 0 };

function dpRender(){
  $("dpTitle").textContent = DP.y + "年" + (DP.m + 1) + "月";
  var first = new Date(DP.y, DP.m, 1);
  var offset = (first.getDay() + 6) % 7;
  var days = new Date(DP.y, DP.m + 1, 0).getDate();
  var digest = {};
  (S.dates || []).forEach(function(d){ if (d.has_digest) digest[d.date] = true; });
  var html = "";
  for (var i = 0; i < offset; i++) html += '<span class="rp-day muted"></span>';
  for (var d = 1; d <= days; d++) {
    var k = rpKey(DP.y, DP.m, d);
    var cls = "rp-day";
    if (digest[k]) cls += " has-digest";
    if(dayPickMode==='report'&&reportRangeMode){
      if(k===reportStart||k===reportEnd) cls+=' edge';
      else if(k>reportStart&&k<reportEnd) cls+=' inrange';
    }else if (k === (dayPickMode==='report' ? $('reportDate').value : S.currentDate)) cls += " sel";
    if (k === S.today) cls += " today";
    var future = k > S.today;
    if (future) cls += " disabled";
    html += '<button type="button" class="' + cls + '" data-day="' + k + '"' +
      (future ? " disabled" : "") + ">" + d + "</button>";
  }
  $("dpGrid").innerHTML = html;
  if(dayPickMode==='report') positionReportCalendar();
}

var dayPickMode='view';
var dayHome=$('dayPop').parentNode,daySibling=$('dayPop').nextSibling;
function positionReportCalendar(){
  var anchor=$('reportDatePick'),box=anchor.getBoundingClientRect(),calendar=$('reportCalendar');
  var above=box.top-12,below=window.innerHeight-box.bottom-12;
  var up=below<calendar.scrollHeight+2&&above>below;
  calendar.style.maxHeight=Math.max(0,up?above:below)+'px';
  calendar.style.top=(up?anchor.offsetTop-calendar.offsetHeight-6:anchor.offsetTop+anchor.offsetHeight+6)+'px';
  calendar.scrollTop=0;
}
window.addEventListener('resize',function(){if(dayPickMode==='report') positionReportCalendar();});
function closeDayPick(){
  var pop=$('dayPop');
  pop.hidden=true;
  if(dayPickMode==='report'){
    $('reportCalendar').hidden=true;
    $('reportDatePick').setAttribute('aria-expanded','false');
    dayHome.insertBefore(pop,daySibling);
  }
  dayPickMode='view';
}
function selectReportDay(key){
  if(reportRangeMode){
    if(!reportStart||reportEnd){reportStart=key;reportEnd='';}
    else [reportStart,reportEnd]=[reportStart,key].sort();
    syncReportRange();
    if(!reportEnd){
      var first=rpParse(key);DP.y=first.y;DP.m=first.m;dpRender();
      $('dpGrid').querySelector('.edge').focus({preventScroll:true});
      return;
    }
    closeDayPick();$('reportDatePick').focus({preventScroll:true});return;
  }
  $('reportDate').value=key;
  $('reportDownloadMsg').textContent='';
  $('reportDateText').textContent=key;
  closeDayPick();
  $('reportDatePick').focus({preventScroll:true});
}
function openDayPick(options){
  closeDayPick();
  options=options||{};
  dayPickMode=options.mode||'view';
  var exporting=dayPickMode==='report';
  var base = rpParse((exporting ? (reportRangeMode&&reportStart)||$('reportDate').value : S.currentDate) || S.today);
  var now = new Date();
  DP.y = base ? base.y : now.getFullYear();
  DP.m = base ? base.m : now.getMonth();
  var pop = $("dayPop");
  if(exporting){
    // Modal dialogs make every outside node inert, including the toolbar popup.
    $('reportCalendar').append(pop);
    $('reportCalendar').hidden=false;
    $('reportDatePick').setAttribute('aria-expanded','true');
    pop.style.left=pop.style.top='';
    pop.hidden=false;
    dpRender();
    return;
  }
  var btn = $('dateBtn').getBoundingClientRect();
  pop.hidden = false;
  pop.style.left = Math.round(btn.left) + "px";
  pop.style.top = Math.round(btn.bottom + window.scrollY) + "px";
  dpRender();
}

$("dateBtn").addEventListener("click", function (e) {
  e.stopPropagation();
  if ($("dayPop").hidden) openDayPick(); else $("dayPop").hidden = true;
});
$("dayPop").addEventListener("click", function (e) { e.stopPropagation(); });
document.addEventListener("click", function () {
  if (!$("dayPop").hidden) closeDayPick();
});
$("dpPrev").addEventListener("click", function () {
  DP.m--; if (DP.m < 0) { DP.m = 11; DP.y--; } dpRender();
});
$("dpNext").addEventListener("click", function () {
  var cy = parseInt(S.today.slice(0,4)), cm = parseInt(S.today.slice(5,7)) - 1;
  if (DP.y > cy || (DP.y === cy && DP.m >= cm)) return;
  DP.m++; if (DP.m > 11) { DP.m = 0; DP.y++; } dpRender();
});
$("dpGrid").addEventListener("click", function (e) {
  var b = e.target.closest("button[data-day]");
  if (!b) return;
  if(dayPickMode==='report') return selectReportDay(b.dataset.day);
  S.currentDate = b.dataset.day;
  $("dateBtnText").textContent = S.currentDate;
  $("dayPop").hidden = true;
  S.filter.domain = ""; S.filter.topic = "";
  loadDigest(S.currentDate);
});
$("dpToday").addEventListener("click", function () {
  if(dayPickMode==='report') return selectReportDay(S.today);
  S.currentDate = S.today;
  $("dateBtnText").textContent = S.currentDate;
  $("dayPop").hidden = true;
  loadDigest(S.currentDate);
});

function loadState(){
  return api("./api/state").then(function(st){
    S.state=st;
    renderDates(st.dates||[], {yesterday: st.yesterday, today: st.today});
    fillSettings(st.config);
    renderScheduleStatus(st);
    renderVisionEnv(st.vision_env);
    renderAbout(st.app||{});
    pollJob();
    if(currentDate()) loadDigest(currentDate());
    if($("view-trend").style.display!=="none") renderTrend();
  }).catch(function(e){
    $("report").innerHTML='<div class="empty">加载失败：'+esc(e.message)+'</div>';
  });
}
function syncRawLinkUI(){
  var rawEl=$("rawLink");
  if(!rawEl) return;
  var r=(S.config&&S.config.render)||{};
  var enabled=r.render_html!==undefined?!!r.render_html:((r.formats||[]).indexOf("html")!==-1);
  rawEl.style.display=enabled?"":"none";
}
function loadDigest(date){
  if(!S.digest||S.digest.date!==date) S.filter={domain:'',topic:'',mode:''};
  var request=S.digestRequest=(S.digestRequest||0)+1;
  S.digest=null;$('hero').replaceChildren();
  $("report").innerHTML='<div class="empty">加载中…</div>';
  $("rawLink").href="./api/report?date="+encodeURIComponent(date);
  syncRawLinkUI();
  api("./api/digest?date="+encodeURIComponent(date))
    .then(function(d){ if(request===S.digestRequest){S.digest=d;renderReport(d);} })
    .catch(function(e){ if(request===S.digestRequest) $("report").innerHTML='<div class="empty">'+esc(e.message)+'</div>'; });
}

/* ---------------- 设置 ---------------- */
var visionProfiles={
  economy:{cap:32,hour:24,text:"节省 · 少取画面，降低用量"},
  balanced:{cap:80,hour:48,text:"均衡 · 长视频分段选图，字幕越充分，取图越少"},
  detailed:{cap:120,hour:72,text:"详细 · 采样更密集，费用可能更高"},
  custom:{text:"自定义 · 直接使用你的上限，不按时长和字幕缩减预算。上限越高，费用可能越高"}
};
function syncVisionControls(){
  var interval=$("visionMode").value==="interval";
  var profile=visionProfiles[$("samplingProfile").value];
  var cap=$("maxFrames").valueAsNumber;
  $("visionIntervalRow").hidden=!interval;
  $("minIntervalSec").disabled=!interval;
  $("visionSmartHint").hidden=interval;
  $("samplingProfile").disabled=interval;
  var description=interval?"按间隔采样 · 精度档位不生效。间隔越短，费用可能越高":profile.text;
  var valid=$("maxFrames").checkValidity();
  var hint=description+"。"+(valid?"每个视频最多 "+cap+" 张。":"请在高级设置中填写有效上限。");
  var batch=$("framesPerRequest").valueAsNumber;
  if(valid && !interval && profile.hour && batch>0 && $("framesPerRequest").checkValidity()){
    var frames=Math.min(cap,profile.hour);
    hint+="以 1 小时无字幕视频为例，最多选 "+frames+" 张，分 "+Math.ceil(frames/batch)+" 批。";
  }
  $("visionProfileHint").textContent=hint;
  $("resetVisionCap").hidden=interval || !profile.cap || cap===profile.cap;
  $("resetVisionCap").textContent=profile.cap?"使用档位默认上限（"+profile.cap+" 张）":"";
  $("visionModelHint").hidden=!$("visionEnabled").checked || !!$("visionModel").value.trim();
  $("visionEnvHint").hidden=!$("visionEnabled").checked;
}
function applyVisionProfile(){
  var profile=visionProfiles[$("samplingProfile").value];
  if(profile.cap) $("maxFrames").value=profile.cap;
  else $("visionAdvanced").open=true;
  syncVisionControls();
}
$("samplingProfile").addEventListener("change",applyVisionProfile);
$("resetVisionCap").addEventListener("click",applyVisionProfile);
$("maxFrames").addEventListener("input",syncVisionControls);
$("framesPerRequest").addEventListener("input",syncVisionControls);
["visionMode","visionEnabled","visionModel"].forEach(function(id){
  $(id).addEventListener("change",syncVisionControls);
});
$("goVisionModel").addEventListener("click",function(event){
  // 避免入口按钮冒泡到弹层外部点击处理器，刚打开就被关闭。
  event.stopPropagation();
  document.querySelector('#setTabs [data-stab="basic"]').click();
  $("visionModel").scrollIntoView({block:"center"});
  $("visionModel").focus();
  $("visionModel").click();
});
function fillSettings(c){
  $("apiKeyHint").textContent=c.llm.api_key.configured
    ? "已配置（末 4 位 "+c.llm.api_key.tail+"），留空不修改":"未配置";
  $("reqInterval").value=c.bilibili.request_interval;
  $("riskPolicy").value=c.bilibili.risk_policy;
  $("baseUrl").value=c.llm.base_url;
  $("itemModel").value=c.llm.item_model;
  $("digestModel").value=c.llm.digest_model;
  $("visionModel").value=c.llm.vision_model||"";
  $("temperature").value=c.llm.temperature;
  $("visionEnabled").checked=!!c.vision.enabled;
  $("visionMode").value=c.vision.scene_detect===false?"interval":"smart";
  $("samplingProfile").value=c.vision.sampling_profile||"balanced";
  $("maxFrames").value=c.vision.max_frames||80;
  $("framesPerRequest").value=c.vision.frames_per_request||4;
  $("minIntervalSec").value=c.vision.min_interval_sec||15;
  $("deduplicate").checked=c.vision.deduplicate!==false;
  $("cropBlackBars").checked=c.vision.crop_black_bars!==false;
  syncVisionControls();
  var sc=c.schedule||{};
  $("schedEnabled").checked=!!sc.enabled;
  $("schedTime").value=sc.time||"08:00";
  $("schedTarget").value=sc.target==="today"?"today":"yesterday";
  var schedDays=Array.isArray(sc.days)?sc.days:[];
  schedDayButtons().forEach(function(b){
    var on=schedDays.indexOf(b.getAttribute("data-day"))>=0;
    b.classList.toggle("on",on);
    b.setAttribute("aria-pressed",on?"true":"false");
  });
  $("schedCatchUp").checked=sc.catch_up!==false;
  $("schedNotify").checked=sc.notify!==false;
  syncScheduleControls();
  var rCfg=c.render||{};
  $("renderHtml").checked=rCfg.render_html!==undefined?!!rCfg.render_html:((rCfg.formats||[]).indexOf("html")!==-1);
  syncRawLinkUI();
  var h=c.webhook||{};
  $("hookEnabled").checked=!!h.enabled;
  $("hookUrl").value="";
  $("hookUrl").dataset.configured=h.url_configured?"yes":"";
  $("hookFormat").value=h.format||"generic";
  $("hookMode").value=h.mode||"summary";
  $("hookReportUrl").value=h.report_url||"";
  syncHookFormatUI();
  $("hookSecretHint").textContent = (h.secret&&h.secret.configured)
    ? "已配置（末 4 位 "+h.secret.tail+"），留空不修改"
    : "钉钉/飞书机器人开了「加签」才需要填";
  var w=c.web||{};
  var gatewayManaged=!!w.gateway_managed;
  $("tcpNetworkDesc").hidden=gatewayManaged;
  $("tcpNetworkControls").style.display=gatewayManaged?"none":"";
  $("gatewayNetworkDesc").hidden=!gatewayManaged;
  $("tcpAuth").hidden=gatewayManaged;
  $("gatewayAuthDesc").hidden=!gatewayManaged;
  if (gatewayManaged) {
    $("lanUrls").textContent=new URL("./", location.href).href;
    $("lanNote").textContent="";
    $("managedWebHint").textContent="";
    $("authPassword").value="";
    $("authPassword2").value="";
    return;
  }
  $("authEnabled").checked=!!w.auth_enabled;
  $("authEnabled").disabled=!!w.auth_from_env;
  $("authPassword").value="";$("authPassword2").value="";
  $("authStatus").textContent = w.auth_from_env
    ? "已由环境变量开启，界面不可修改"
    : (w.auth_enabled ? "已开启：打开面板需要登录" : "未开启：同网段设备可直接打开面板");
  $("logoutControls").hidden = !w.auth_enabled;
  $("authEnvNote").textContent = w.auth_from_env
    ? "当前口令来自部署环境变量 GAZE_PANEL_TOKEN，如需修改请改部署配置。"
    : "";
  $("allowLan").checked=!!w.allow_lan;
  $("webPort").value=w.port||8787;
  var locked = (w.env_overrides||[]).filter(function(row){return row.active && row.section==="web";});
  [["allowLan","allow_lan"],["webPort","port"]].forEach(function(pair){
    $(pair[0]).disabled=locked.some(function(row){return row.key===pair[1];});
  });
  $("managedWebHint").textContent=locked.length?"部分设置由部署环境控制："+locked.map(function(row){return row.env;}).join("、")+"。Docker 宿主机端口请在 Compose 中修改。":"";
  (function(){
    if (w.docker_managed) {
      $("lanUrls").textContent=location.origin;
      $("lanNote").textContent="容器内监听地址不代表宿主机对外开放；访问范围与端口以 Compose 映射为准。";
      return;
    }
    var urls=(w.urls||[]);
    var list = urls.length
      ? urls.map(function(u){var h=safeUrl(u);
          return h?'<a href="'+esc(h)+'" target="_blank" rel="noopener" style="color:var(--accent)">'+esc(h)+'</a>':'';}).join(' · ')
      : '<span class="muted">未检测到局域网地址</span>';
    $("lanUrls").innerHTML = (w.allow_lan ? "" : '<span class="muted">（开启后可用）</span> ') + list;
    var note="";
    if(w.allow_lan && !w.listening_lan){
      note='<div class="warn">已开启，但当前进程仍在监听 '+esc(w.bound_host||"127.0.0.1")+
        '，<b>需要重启面板才生效</b>：关闭窗口后重新运行 <code>python -m gaze.cli serve</code>。</div>';
    }else if(w.allow_lan){
      note='<div class="warn okbox">已在监听 '+esc(w.bound_host)+'，同网段设备可用上面的地址访问。</div>';
    }else{
      note='<div class="hint">当前仅本机可访问：http://127.0.0.1:'+(w.bound_port||8787)+'</div>';
    }
    $("lanNote").innerHTML=note;
  })();
}
function saveSettings(){
  var invalid=["maxFrames","framesPerRequest","minIntervalSec"].find(function(id){
    return !$(id).disabled && !$(id).checkValidity();
  });
  if(invalid){
    document.querySelector('#setTabs [data-stab="digest"]').click();
    $("visionAdvanced").open=true;
    $(invalid).reportValidity();
    return;
  }
  var body={
    bilibili:{request_interval:parseFloat($("reqInterval").value)||1.2,risk_policy:$("riskPolicy").value},
    llm:{api_key:$("apiKey").value,base_url:$("baseUrl").value.trim(),
      item_model:$("itemModel").value.trim(),digest_model:$("digestModel").value.trim(),
      vision_model:$("visionModel").value.trim(),temperature:parseFloat($("temperature").value)},
    vision:{enabled:$("visionEnabled").checked,
      sampling_profile:$("samplingProfile").value,
      scene_detect:$("visionMode").value==="smart",
      max_frames:$("maxFrames").valueAsNumber,
      frames_per_request:$("framesPerRequest").valueAsNumber,
      min_interval_sec:$("minIntervalSec").disabled?undefined:$("minIntervalSec").valueAsNumber,
      deduplicate:$("deduplicate").checked,
      crop_black_bars:$("cropBlackBars").checked},
    schedule:{enabled:$("schedEnabled").checked, time:$("schedTime").value||"08:00",
      days:schedSelectedDays(), target:$("schedTarget").value,
      notify:$("schedNotify").checked, catch_up:$("schedCatchUp").checked},
    render:{render_html:$("renderHtml").checked},
    web:{allow_lan:$("allowLan").checked, port:parseInt($("webPort").value,10)||8787,
      auth_enabled:$("authEnabled").checked, auth_password:$("authPassword").value},
    webhook:{enabled:$("hookEnabled").checked, url:$("hookUrl").value.trim(),
      format:$("hookFormat").value, mode:$("hookMode").value,
      secret:$("hookSecret").value, report_url:$("hookReportUrl").value.trim()}
  };
  if($("tcpAuth").hidden){
    delete body.web;
  }else{
    if($("allowLan").disabled) delete body.web.allow_lan;
    if($("authEnabled").disabled) delete body.web.auth_enabled;
    // 开启口令时先校验两次输入
    if(body.web.auth_enabled && body.web.auth_password){
      if(body.web.auth_password.length<10){ $("saveMsg").textContent="口令至少 10 位"; return; }
      if(body.web.auth_password!==$("authPassword2").value){ $("saveMsg").textContent="两次输入的口令不一致"; return; }
    }
    if($("webPort").disabled) delete body.web.port;
  }
  if(!speechSettings.attach(body)) return;
  $("btnSave").disabled=true;
  $("saveMsg").textContent="保存中…";
  api("./api/config",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(body)})
    .then(function(r){
      S.config=r.config;
      if(r.speech) speechSettings.saved(r.speech);
      fillSettings(r.config);
      if(r.schedule) renderScheduleStatus({schedule:r.schedule});
      $("apiKey").value="";$("hookSecret").value="";
      accountPanel.refresh();
      if(r.restarting){
        var target=r.restart_url||(location.origin);
        $("saveMsg").textContent="已保存，面板正在重启…";
        toast("配置已保存，正在重启面板");
        waitForRestart(target);
        return;
      }
      $("saveMsg").textContent="已保存";
      toast("设置已保存");
    })
    .catch(function(e){$("saveMsg").textContent="保存失败："+e.message;})
    .finally(function(){ $("btnSave").disabled=false; if(body.speech) speechSettings.unlock(); });
}

/* ---------------- 定时自动生成 ---------------- */
function schedDayButtons(){
  var box=$("schedDays");
  if(!box) return [];
  return Array.prototype.slice.call(box.querySelectorAll("[data-day]"));
}
function schedSelectedDays(){
  return schedDayButtons().filter(function(b){return b.classList.contains("on");})
    .map(function(b){return b.getAttribute("data-day");});
}
/* 未启用时，时间/目标/星期/两个开关都不可操作；星期胶囊用 pointer-events 挡住点击 */
function syncScheduleControls(){
  var enabled=!!($("schedEnabled")&&$("schedEnabled").checked);
  ["schedTime","schedTarget","schedCatchUp","schedNotify"].forEach(function(id){
    var el=$(id); if(el) el.disabled=!enabled;
  });
  var box=$("schedDays");
  if(box){
    box.style.pointerEvents=enabled?"":"none";
    box.style.opacity=enabled?"":"0.45";
  }
}
/* ISO 时间转本地显示；解析失败就原样返回 */
function fmtScheduleTime(iso){
  var raw=String(iso==null?"":iso);
  if(!raw) return "";
  var d=new Date(raw);
  if(isNaN(d.getTime())) return raw;
  function pad(n){return (n<10?"0":"")+n;}
  return d.getFullYear()+"-"+pad(d.getMonth()+1)+"-"+pad(d.getDate())+
    " "+pad(d.getHours())+":"+pad(d.getMinutes());
}
function renderVisionEnv(info){
  var el=$("visionEnvHint");
  if(!el) return;
  info=info||{};
  if(!info.enabled){ el.textContent="保存后检查官方预览图是否可用"; return; }
  if(info.ready){ el.textContent="官方预览图 · 可用"; return; }
  el.textContent="官方预览图 · 不可用"+(info.reason?"："+info.reason:"");
}
function renderScheduleStatus(state){
  var el=$("schedStatus");
  if(!el) return;
  var s=(state&&state.schedule)||{};
  var lines=[];
  if(!s.enabled){
    lines.push("未启用");
  }else{
    lines.push(s.next_run?"下次运行："+fmtScheduleTime(s.next_run):"已启用，等待计算下次运行时间");
    if(s.last_status==="ok") lines.push("上次运行：成功");
    else if(s.last_status==="skipped") lines.push("上次运行：跳过（已有任务或未满足条件）");
    else if(s.last_status==="error") lines.push("上次运行：失败"+(s.last_error?"（"+s.last_error+"）":""));
  }
  el.innerHTML=lines.map(function(line){return esc(line);}).join("<br>");
}
if($("schedEnabled")) $("schedEnabled").addEventListener("change",syncScheduleControls);
if($("schedDays")) $("schedDays").addEventListener("click",function(e){
  var box=$("schedDays"), b=e.target.closest&&e.target.closest("[data-day]");
  if(!b||!box.contains(b)) return;
  e.preventDefault();
  if($("schedEnabled")&&!$("schedEnabled").checked) return;
  var on=!b.classList.contains("on");
  b.classList.toggle("on",on);
  b.setAttribute("aria-pressed",on?"true":"false");
});

/* 面板重启后：轮询直到服务回来，再自动跳转 */
function waitForRestart(target){
  var tries=0, maxTries=25;
  function ping(){
    tries++;
    fetch("./api/state",{cache:"no-store"})
      .then(function(r){ return r.ok ? r.json() : null; })
      .then(function(){
        $("saveMsg").textContent="面板已重启 ✓";
        toast("面板已重启");
        var base=new URL("./", location.href);
        var dest=null;
        try{ if(target) dest=new URL(target, base); }catch(e){ dest=null; }
        if(dest && dest.origin!==location.origin){
          $("saveMsg").textContent="面板已重启，即将跳转到 "+dest.origin+base.pathname;
          setTimeout(function(){ location.href=dest.origin+base.pathname+"#settings"; }, 800);
        }else{
          setTimeout(function(){ location.reload(); }, 700);
        }
      })
      .catch(function(){
        if(tries<maxTries){
          $("saveMsg").textContent="正在等待面板重启…（"+tries+"）";
          setTimeout(ping,900);
        }else{
          $("saveMsg").textContent="重启超时，请手动重新运行 python -m gaze.cli serve";
        }
      });
  }
  setTimeout(ping,900);
}

/* 关于：版本 / 项目主页 */
function renderAbout(app){
  var ver=app.version||"—";
  $("aboutVersion").textContent=ver;
  var home=safeUrl(app.homepage);
  $("aboutHomepage").innerHTML = home
    ? '<a href="'+esc(home)+'" target="_blank" rel="noopener" style="color:var(--accent)">观己 Gaze ↗</a>'
    : '<span class="muted">—</span>';
  var foot=document.querySelector(".side-foot");
  if(foot && ver!=="—"){
    foot.innerHTML='观己 · gaze v'+esc(ver)+'<br>数据仅存本机 · 只读访问你的观看记录';
  }
}

/* ---------------- Webhook 格式联动（飞书只需要 token） ---------------- */
function syncHookFormatUI() {
  var sel = $("hookFormat");
  if (!sel) return;
  var f = sel.value || "generic";
  var isFs = f === "feishu";
  if ($("hookUrlLabel")) $("hookUrlLabel").textContent = isFs ? "飞书 Token / 地址" : "Webhook 地址";
  if ($("hookUrl")) {
    $("hookUrl").placeholder = isFs
      ? "a18aaede-7976-470e-bc27-287028bc0c1d（或整条 Webhook 地址）"
      : "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=...";
  }
  if ($("hookUrlHint")) {
    $("hookUrlHint").textContent = isFs
      ? "只填 token 即可，程序会自动拼成 https://open.feishu.cn/open-apis/bot/v2/hook/<token>"
      : "群机器人里复制来的完整 URL";
  }
  if ($("hookUrl") && $("hookUrl").dataset.configured) {
    $("hookUrl").placeholder = "已配置，留空不修改";
    $("hookUrlHint").textContent = "地址不回显；留空可测试已保存的地址。";
  }
  if ($("feishuHelp")) $("feishuHelp").style.display = isFs ? "" : "none";
  if ($("hookReportRow")) $("hookReportRow").style.display = isFs ? "" : "none";
  if ($("hookSecretHint")) {
    if (isFs) $("hookSecretHint").textContent = "飞书机器人开了「签名校验」才需要填；没开就留空";
    else if (f === "dingtalk") $("hookSecretHint").textContent = "钉钉机器人开了「加签」才需要填；没开就留空";
    else $("hookSecretHint").textContent = "该平台一般不需要加签";
  }
}

function autoPickHookFormat() {
  var el = $("hookUrl");
  if (!el) return;
  var u = (el.value || "").toLowerCase();
  var map = [["open.feishu.cn", "feishu"], ["open.larksuite.com", "feishu"],
             ["qyapi.weixin.qq.com", "wecom"], ["oapi.dingtalk.com", "dingtalk"],
             ["hooks.slack.com", "slack"]];
  for (var i = 0; i < map.length; i++) {
    if (u.indexOf(map[i][0]) >= 0) {
      if ($("hookFormat") && $("hookFormat").value !== map[i][1]) {
        $("hookFormat").value = map[i][1];
        syncHookFormatUI();
      }
      return;
    }
  }
}

(function bindHookUI() {
  if ($("hookFormat")) $("hookFormat").addEventListener("change", syncHookFormatUI);
  if ($("hookUrl")) {
    $("hookUrl").addEventListener("input", autoPickHookFormat);
    $("hookUrl").addEventListener("blur", autoPickHookFormat);
  }
})();

/* ---------------- 模型下拉（上筛选 + 下列表） ---------------- */
function modelLabel(id) {
  var parts = String(id).split("/");
  return parts[parts.length - 1] || id;
}

function renderModelList(filter) {
  var f = (filter || "").trim().toLowerCase();
  var models = S.models || [];
  var list = models.filter(function (m) { return !f || String(m).toLowerCase().indexOf(f) >= 0; });
  if ($("modelMeta")) {
    $("modelMeta").textContent = f
      ? "匹配 " + list.length + " / 共 " + models.length + " 个"
      : "共 " + models.length + " 个模型，点选即可";
  }
  if (!$("modelList")) return;
  var current = (S.modelField && $(S.modelField)) ? String($(S.modelField).value || "") : "";
  $("modelList").innerHTML = list.length
    ? list.map(function (m) {
        var active = String(m) === current ? " active" : "";
        return '<button type="button" class="modelitem' + active + '" data-model="' + esc(String(m)) + '">' +
          "<b>" + esc(modelLabel(m)) + "</b><span>" + esc(String(m)) + "</span></button>";
      }).join("")
    : '<div class="modelempty">' + (models.length ? "没有匹配的模型" : "还没有扫描结果，先点「扫描模型」") + "</div>";
}

/* 把弹窗贴在对应输入框下方；下方放不下就翻到上方，并夹在视口内。 */
function positionModelPop(anchorEl) {
  var pop = $("modelPop");
  if (!pop || pop.hidden || !anchorEl) return;
  var wrap = anchorEl.closest ? (anchorEl.closest(".modelwrap") || anchorEl) : anchorEl;
  var rect = wrap.getBoundingClientRect ? wrap.getBoundingClientRect() : null;
  var vw = window.innerWidth, vh = window.innerHeight;
  var width = Math.min(420, vw - 24);
  pop.style.width = width + "px";
  pop.style.maxHeight = Math.max(200, vh - 24) + "px";
  pop.style.overflowY = "auto";
  if (!rect) { pop.style.left = "12px"; pop.style.top = "12px"; return; }
  pop.style.left = Math.max(12, Math.min(rect.left, vw - width - 12)) + "px";
  var h = pop.offsetHeight || 300;
  var below = rect.bottom + 8;
  var above = rect.top - h - 8;
  var top = below;
  if (below + h > vh - 12 && above >= 12) top = above;
  if (top + h > vh - 12) top = Math.max(12, vh - 12 - h);
  pop.style.top = Math.round(Math.max(12, top)) + "px";
}

function openModelPick(field, anchorEl) {
  S.modelField = field;
  S.modelAnchor = anchorEl;
  var pop = $("modelPop");
  if (!pop) return;
  pop.hidden = false;
  $("modelSearch").value = "";
  renderModelList("");
  positionModelPop(anchorEl);
  $("modelSearch").focus();
}

/* 没有扫描结果时，点开下拉自动扫一次；有缓存则直接展示。 */
function openModelPicker(field, btn) {
  var models = S.models || [];
  openModelPick(field, btn);
  if (models.length) return;
  $("modelMeta").textContent = "还没有模型列表，正在自动扫描…";
  $("modelList").innerHTML = '<div class="modelempty">扫描中…</div>';
  scanModels().then(function () {
    if (!$("modelPop").hidden) { renderModelList(""); positionModelPop(S.modelAnchor); }
  }).catch(function (e) {
    $("modelMeta").textContent = "";
    $("modelList").innerHTML = '<div class="modelempty">' + esc(e.message) + '</div>';
    positionModelPop(S.modelAnchor);
  });
}

window.addEventListener("resize", function () {
  if ($("modelPop") && !$("modelPop").hidden) positionModelPop(S.modelAnchor);
  layoutHeatmap();
});
window.addEventListener("scroll", function () {
  if ($("modelPop") && !$("modelPop").hidden) positionModelPop(S.modelAnchor);
}, true);

function closeModelPick() { if ($("modelPop")) $("modelPop").hidden = true; }

function pickModel(value) {
  var el = $(S.modelField || "itemModel");
  if (el) { el.value = value; el.dispatchEvent(new Event("change", { bubbles: true })); }
  closeModelPick();
}

document.addEventListener("click", function (e) {
  var field = e.target.closest && e.target.closest(".modelwrap input[data-pick]");
  if (field) { e.preventDefault(); e.stopPropagation(); openModelPicker(field.id, field); return; }
  var item = e.target.closest && e.target.closest(".modelitem[data-model]");
  if (item) { pickModel(item.dataset.model); return; }
  if (!e.target.closest || !e.target.closest("#modelPop")) closeModelPick();
});

if ($("modelSearch")) {
  $("modelSearch").addEventListener("input", function () { renderModelList(this.value); });
  $("modelSearch").addEventListener("keydown", function (e) {
    if (e.key === "Enter") {
      e.preventDefault();
      var typed = (this.value || "").trim();
      var first = $("modelList").querySelector(".modelitem[data-model]");
      if (typed && first) pickModel(first.dataset.model);
      else if (typed) pickModel(typed);   // 允许手填任意模型 id
    } else if (e.key === "Escape") { closeModelPick(); }
  });
}

$("btnSave").addEventListener("click", saveSettings);

$("btnLogout").addEventListener("click", function () {
  fetch("./api/logout", { method: "POST", headers: { "Content-Type": "application/json" } })
    .finally(function () { location.href = new URL("./login", location.href).href; });
});

var scanning = null;

/* 扫描模型；手动点按钮和点开下拉都会走这里，重复点击复用同一次请求。 */
function scanModels() {
  var base = ($("baseUrl").value || "").trim();
  if (!base) return Promise.reject(new Error("请先填写 Base URL"));
  if (scanning) return scanning;
  $("scanMsg").textContent = "扫描中…";
  $("btnScanModels").disabled = true;
  scanning = api("./api/llm/models", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ base_url: base, api_key: $("apiKey").value })
  }).then(function (r) {
    S.models = r.models || [];
    var msg = "找到 " + r.count + " 个模型，点模型框右侧 ▾ 选择";
    if (r.vision_candidates && r.vision_candidates.length) {
      msg += "；疑似支持图像：" + r.vision_candidates.slice(0, 3).join("、");
    }
    $("scanMsg").textContent = msg;
    renderModelList("");
    return r;
  }).catch(function (e) {
    $("scanMsg").textContent = "扫描失败：" + e.message;
    throw e;
  });
  scanning.then(finish, finish);
  function finish() { scanning = null; $("btnScanModels").disabled = false; }
  return scanning;
}

/* 手动点击扫描：只更新提示与缓存，不自动弹出下拉。 */
$("btnScanModels").addEventListener("click", function () {
  scanModels().then(function (r) {
    toast("已获取 " + r.count + " 个模型");
  }).catch(function () {});
});

$("btnHookTest").addEventListener("click", function () {
  var url = ($("hookUrl").value || "").trim();
  if (!url && !$("hookUrl").dataset.configured) { $("hookTestMsg").textContent = "请先填写 Webhook 地址"; return; }
  $("hookTestMsg").textContent = "发送中…";
  api("./api/webhook/test", {
    method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ url: url, format: $("hookFormat").value, secret: $("hookSecret").value })
  }).then(function (r) {
    var res = r.result || {};
    var code = res.status ? ("（HTTP " + res.status + "）") : "";
    $("hookTestMsg").textContent = res.ok ? "✓ 发送成功" : ("✗ 失败" + code + "：" + (res.detail || "未知"));
  }).catch(function (e) {
    $("hookTestMsg").textContent = "✗ 失败：" + e.message;
  });
});

/* ---------------- 任务 ---------------- */
var job={}, stopPending=false, generateTitle=$("btnBatch").title;
function setBusy(j){
  if(job.running&&!j.running) storageFreshUntil=0;
  job=j;
  var running=!!j.running, stopping=running && (stopPending || !!j.cancelling);
  updateLogActions();
  var top=$("btnBatch"), log=$("btnStopJob"), p=j.progress||{};
  var progress=[p.current_date, p.total?"已完成 "+(p.completed||0)+" / "+p.total+" 天":""].filter(Boolean).join(" · ");
  top.classList.toggle("running",running);
  top.disabled=log.disabled=stopping;
  $("batchLabel").textContent=stopping?"停止中…":running?"停止":"生成";
  top.title=running?[stopping?"正在停止":"停止生成",progress].filter(Boolean).join(" · "):generateTitle;
  log.style.display=running?"":"none";
  log.textContent=stopping?"正在停止…":"停止任务";
  if($("btnFetchThis")) $("btnFetchThis").disabled=running;
  $("stopProgress").textContent=progress;
  if((!running || stopping) && $("stopDialog").open) $("stopDialog").close();
}
function askStop(){
  if(job.running && !job.cancelling && !stopPending) $("stopDialog").showModal();
}
$("btnStopJob").addEventListener("click",askStop);
$("confirmStop").addEventListener("click",function(){
  if(!job.running || job.cancelling || stopPending) return;
  stopPending=true;
  setBusy(job);
  api("./api/job/cancel",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"})
    .then(function(r){
      if(r.cancelling && job.running) job.cancelling=true;
      toast(r.cancelling?"已发送停止指令，当前条收尾后停止":"任务已结束");
    })
    .catch(function(e){toast("停止失败："+e.message);})
    .finally(function(){stopPending=false;setBusy(job);});
});

var jobPolling=false;
function pollJob(loop){
  if(jobPolling) return;
  jobPolling=true;
  function tick(){
    api("./api/job").then(function(j){
      var result=j.last_result;
      setBusy(j);
      if(S.view==="logs") syncLogRevision();
      if(j.schedule) renderScheduleStatus({schedule:j.schedule});
      if(j.vision_env) renderVisionEnv(j.vision_env);
      if(j.running){
        loop=true;
        setTimeout(tick,1200);
        return;
      }
      jobPolling=false;
      if(loop){loadState();loadLlmUsage();toast(result && result.ok?"已完成":"任务已结束，请查看结果");}
    }).catch(function(){
      if(loop){$("btnBatch").title="暂时无法读取任务状态，正在重试…";setTimeout(tick,2000);}
      else jobPolling=false;
    });
  }
  tick();
}

/* ---------------- 字幕弹窗 ---------------- */
function speechLabel(source){
  return ({'asr-local':'本地转写','asr-cloud':'云端转写','asr-bcut':'在线语音转写服务',asr:'语音转写',text:'文字材料',cc:'人工字幕',ai:'AI 字幕'})[source]||'无独立字幕';
}
var transcriptRequest=0;
$("report").addEventListener("click",function(e){
  var button=e.target.closest("button[data-tr]");
  if(button) openTranscript(button.dataset.tr);
});
$("modalClose").addEventListener("click",function(){ $("modal").close(); });
$("modal").addEventListener("click",function(e){
  if(e.target!==this) return;
  var rect=this.getBoundingClientRect();
  if(e.clientX<rect.left||e.clientX>rect.right||e.clientY<rect.top||e.clientY>rect.bottom) this.close();
});
function openTranscript(bvid){
  var request=++transcriptRequest, dialog=$("modal");
  $("modalTitle").textContent="字幕原文 · "+bvid;
  $("modalMeta").textContent="加载中…";
  $("modalBody").innerHTML="";
  if(!dialog.open) dialog.showModal();
  api("./api/transcript?bvid="+encodeURIComponent(bvid),{cache:"no-store"}).then(function(t){
    if(!dialog.open||request!==transcriptRequest) return;
    if(t.bvid!==bvid) throw new Error("字幕与所选视频不匹配");
    if(/^asr/.test(t.source)) $("modalTitle").textContent="转写原文 · "+bvid;
    $("modalMeta").textContent="来源 "+speechLabel(t.source)+" · 语言 "+(t.language||"—")+
      " · "+t.chars+" 字 · 覆盖率 "+Math.round((t.coverage||0)*100)+"%"+
      (t.notes?" · "+t.notes:"");
    if(!t.segments||!t.segments.length){
      $("modalBody").textContent=t.text||"这条视频没有可用的字幕。";
      return;
    }
    $("modalBody").innerHTML=t.segments.map(function(s){
      var m=Math.floor(s.start/60),sec=Math.floor(s.start%60);
      var ts=(m<10?"0":"")+m+":"+(sec<10?"0":"")+sec;
      return '<div class="segline"><span class="ts">'+ts+'</span><span>'+esc(s.text)+'</span></div>';
    }).join("");
  }).catch(function(e){
    if(dialog.open&&request===transcriptRequest) $("modalMeta").textContent="加载失败："+e.message;
  });
}

/* ---------------- 导航 ---------------- */
function switchView(name){
  S.view=name;
  ecSweep();
  document.querySelectorAll(".nav-item").forEach(function(el){
    el.classList.toggle("on",el.getAttribute("data-view")===name);
  });
  $("view-report").style.display=name==="report"?"":"none";
  $("view-trend").style.display=name==="trend"?"":"none";
  $("view-profile").style.display=name==="profile"?"":"none";
  $("view-logs").style.display=name==="logs"?"":"none";
  $("view-settings").style.display=name==="settings"?"":"none";
  accountPanel.navigate();
  if(name==="report" && S.themeDirty && S.digest){ S.themeDirty=false; renderReport(S.digest); }
  if(name==="trend") renderTrend();
  if(name==="profile") renderProfile();
  if(name==="logs") refreshLogs();
  if(document.querySelector('[data-stab="storage"].on')){
    if(name==="settings") enterStorage(); else leaveStorage();
  }
  if(document.querySelector('[data-stab="backup"].on')){
    if(name==="settings") enterBackup(); else leaveBackup();
  }
  document.body.scrollTop=0;window.scrollTo(0,0);
  var tb=document.querySelector(".topbar");
  if(tb) tb.classList.remove("topbar-hidden");
  history.replaceState(null,"",name==="report"?"#":"#"+name);
}
document.querySelectorAll(".nav-item").forEach(function(el){
  el.addEventListener("click",function(){switchView(el.getAttribute("data-view"));});
});

function fmtNum(n){
  var v=Number(n)||0;
  return v.toLocaleString("zh-CN");
}
function fmtTokens(n){
  var v=Number(n)||0;
  if(v<0) return "-"+fmtTokens(-v);
  if(v<1000) return String(Math.round(v));
  if(v<999950) return (v/1e3).toFixed(1).replace(/\.0$/,"")+"K";
  if(v<999950000) return (v/1e6).toFixed(2).replace(/\.?0+$/,"")+"M";
  return (v/1e9).toFixed(2).replace(/\.?0+$/,"")+"B";
}
function loadLlmUsage(){
  var kpi=$("llmUsageKpi"), detail=$("llmUsageDetail");
  if(!kpi||!detail) return;
  api("./api/llm/usage").then(function(u){
    var cards=[
      {label:"今日 Token",data:u.today||{}},
      {label:"近 7 天 Token",data:u.days_7||{}},
      {label:"累计总 Token",data:u.all_time||{}}
    ];
    kpi.innerHTML=cards.map(function(c){
      var d=c.data;
      return '<div class="usage-kpi">'
        +'<div class="uk-label">'+esc(c.label)+'</div>'
        +'<div class="uk-val" title="'+fmtNum(d.total_tokens)+' tokens">'+fmtTokens(d.total_tokens)+'</div>'
        +'<div class="uk-sub">'+fmtNum(d.calls)+' 次请求 · 输入 <span title="'+fmtNum(d.prompt_tokens)+' tokens">'+fmtTokens(d.prompt_tokens)+'</span> / 输出 <span title="'+fmtNum(d.completion_tokens)+' tokens">'+fmtTokens(d.completion_tokens)+'</span></div>'
        +'</div>';
    }).join("");
    var models=u.by_model||[];
    var modelHtml='<div class="usage-card"><h3>按模型统计</h3>'+(models.length
      ?'<div class="usage-table-wrap"><table class="usage-table"><thead><tr><th>模型</th><th class="num">次数</th><th class="num">总 Token</th></tr></thead><tbody>'
        +models.map(function(m){
          return '<tr><td class="mono" title="'+esc(m.model)+'">'+esc(m.model)+'</td>'
            +'<td class="num">'+fmtNum(m.calls)+'</td>'
            +'<td class="num" title="'+fmtNum(m.total_tokens)+' tokens">'+fmtTokens(m.total_tokens)+'</td></tr>';
        }).join("")+'</tbody></table></div>'
      :'<div class="muted" style="font-size:12px">暂无调用记录，触发生成任务后会自动累计。</div>')+'</div>';
    var days=u.recent_days||[];
    var daysHtml='<div class="usage-card"><h3>近期每日用量（近 14 天）</h3>'+(days.length
      ?'<div class="usage-table-wrap"><table class="usage-table"><thead><tr><th>日期</th><th class="num">次数</th><th class="num">总 Token</th></tr></thead><tbody>'
        +days.slice(0,14).map(function(r){
          return '<tr><td>'+esc(r.date)+'</td>'
            +'<td class="num">'+fmtNum(r.calls)+'</td>'
            +'<td class="num" title="'+fmtNum(r.total_tokens)+' tokens">'+fmtTokens(r.total_tokens)+'</td></tr>';
        }).join("")+'</tbody></table></div>'
      :'<div class="muted" style="font-size:12px">暂无按日记录。</div>')+'</div>';
    detail.innerHTML=modelHtml+daysHtml;
  }).catch(function(e){
    kpi.innerHTML='<div class="muted" style="font-size:12px">加载统计失败：'+esc(e.message)+'</div>';
    detail.innerHTML="";
  });
}
if($("btnRefreshUsage")) $("btnRefreshUsage").addEventListener("click",loadLlmUsage);

/* 任务日志。每次切换创建独立状态，迟到的响应只属于原视图。 */
var logFilters=document.querySelectorAll("[data-log-level]"), logState={}, logIdleTimer, logClearing=false;
var logStatuses={running:"运行中",success:"已完成",failed:"失败",cancelled:"已停止",interrupted:"中断",partial:"部分完成",skipped:"已跳过"};
function updateLogActions(){
  var busy=job.running||logState.running||logClearing;
  $("logClear").disabled=$("logClearConfirm").disabled=!!busy||!logState.hasRuns;
  $("logClear").title=job.running||logState.running?"任务运行中，结束后可清空":"";
  if(busy&&$("logClearDialog").open) $("logClearDialog").close();
  $("logCopy").disabled=$("logDownload").disabled=!logState.id||!!logState.exporting||logClearing;
  $("logRun").disabled=logClearing;
  logFilters.forEach(function(b){b.disabled=logClearing;});
  $("logEarlier").hidden=!logState.more;
  $("logEarlier").disabled=!!logState.loading||logClearing;
}
function renderLogRuns(data,earlier){
  var select=$("logRun"), runs=data.runs;
  var current=logState.run==="latest"&&!earlier?data.run:runs[0];
  logState.running=runs.some(function(r){return r.status==="running";});
  logState.hasRuns=!!runs.length;
  function describe(r){
    return [r.started,r.source==="scheduled"?"定时":"手动",logStatuses[r.status],r.dates].filter(Boolean).join(" · ");
  }
  var options=[["latest",current?(current.status==="running"?"当前任务 · ":"最近任务 · ")+describe(current):"暂无任务"]];
  runs.forEach(function(r){
    if(!current||current.id!==r.id) options.push([String(r.id),describe(r)]);
  });
  if(logState.run!=="latest"&&!options.some(function(o){return o[0]===logState.run;})){
    options.push([logState.run,data.run?describe(data.run):"该任务已移除"]);
  }
  var key=JSON.stringify(options);
  if(select.dataset.options!==key){
    select.replaceChildren();
    options.forEach(function(o){select.add(new Option(o[1],o[0]));});
    select.value=logState.run;
    select.dataset.options=key;
  }
}
function logSelected(){
  var s=window.getSelection();
  return s&&!s.isCollapsed&&s.containsNode($("logBox"),true);
}
function renderLogEntries(data,entries,earlier){
  var state=logState, box=$("logBox"), id=data.run&&data.run.id;
  if(state.id!==id){
    box.replaceChildren();
    state.id=id;
    state.last=state.first=0;
  }
  logFilters.forEach(function(b){
    b.querySelector("span").textContent=fmtNum(data.counts[b.dataset.logLevel||"total"]);
  });
  if(!state.first||earlier) state.more=data.has_more;
  if(!state.first&&!entries.length){
    var empty=document.createElement("div");
    empty.className="log-empty";
    empty.textContent=!id?(state.run==="latest"?"还没有日志。点顶部「生成」开始任务。":"该任务已移除，请选择其他任务。"):
      state.level?"该任务暂无"+(state.level==="WARN"?"警告":"错误")+"日志。":"暂无日志。";
    box.replaceChildren(empty);
    return;
  }
  var rows=document.createDocumentFragment();
  entries.forEach(function(e){
    if(state.first&&(earlier?e.id>=state.first:e.id<=state.last)) return;
    var row=document.createElement("div");
    row.className="log-entry";
    row.dataset.level=e.level;
    row.textContent=e.text;
    rows.appendChild(row);
  });
  if(!rows.childNodes.length) return;
  var height=box.scrollHeight, top=box.scrollTop;
  var follow=!state.first||(height-top-box.clientHeight<24&&!logSelected());
  if(!state.first) box.replaceChildren();
  if(earlier){
    box.prepend(rows);
    box.scrollTop=top+box.scrollHeight-height;
  }else{
    box.appendChild(rows);
    if(follow) box.scrollTop=box.scrollHeight;
  }
  if(earlier||!state.first) state.first=entries[0].id;
  if(!earlier) state.last=entries[entries.length-1].id;
}
async function loadLogPage(earlier){
  var state=logState;
  if(state.loading||logClearing) return;
  state.loading=true;
  updateLogActions();
  var revision=job.log_revision, running=job.running;
  function page(run,before){
    return api("./api/logs?run="+run+(state.level?"&level="+state.level:"")+(before?"&before="+before:""));
  }
  try{
    var data=await page(earlier?state.id:state.run,earlier?state.first:0);
    if(state!==logState) return;
    var entries=data.entries;
    // 两次刷新间可能产生超过一页的新日志，按事件游标补齐中间各页。
    var more=data.has_more;
    while(!earlier&&state.last&&data.run&&state.id===data.run.id&&more&&entries.length&&entries[0].id>state.last){
      var previous=await page(state.id,entries[0].id);
      if(state!==logState) return;
      if(!previous.entries.length) break;
      entries=previous.entries.concat(entries);
      more=previous.has_more;
    }
    if(!earlier&&state.id&&state.id!==(data.run&&data.run.id)&&logSelected()) return;
    renderLogRuns(data,earlier);
    renderLogEntries(data,entries,earlier);
    $("logMessage").textContent=data.warning||"";
    if(!earlier){state.revision=revision;state.jobRunning=running;}
  }catch(e){
    if(state===logState){
      if(!state.first) $("logBox").replaceChildren();
      $("logMessage").textContent="日志加载失败，点击「日志」重试。"+e.message;
    }
  }finally{
    state.loading=false;
    if(state===logState){
      updateLogActions();
      if(state.pending){state.pending=false;syncLogRevision();}
    }
  }
}
function syncLogRevision(){
  if(logState.loading){logState.pending=true;return;}
  if(job.log_revision==null||job.log_revision!==logState.revision||job.running!==logState.jobRunning) loadLogPage(false);
}
function selectLog(run,level){
  logState={run:run,level:level,first:0,last:0};
  logFilters.forEach(function(b){b.setAttribute("aria-pressed",String(b.dataset.logLevel===level));});
  $("logBox").textContent="加载中…";
  $("logMessage").textContent="";
  loadLogPage(false);
}
$("logRun").addEventListener("change",function(){selectLog(this.value,logState.level);});
logFilters.forEach(function(b){b.addEventListener("click",function(){selectLog(logState.run,b.dataset.logLevel);});});
$("logEarlier").addEventListener("click",function(){loadLogPage(true);});
async function copyLogText(text){
  if(navigator.clipboard&&navigator.clipboard.writeText){
    try{await navigator.clipboard.writeText(text);return;}catch(e){/* 尝试 HTTP 兼容方式 */}
  }
  var field=document.createElement("textarea"), focus=document.activeElement;
  field.value=text;
  field.readOnly=true;
  field.style.cssText="position:fixed;top:0;left:0;opacity:0";
  document.body.appendChild(field);
  try{
    field.select();
    if(!document.execCommand("copy")) throw new Error("浏览器禁止复制，请下载 TXT");
  }finally{field.remove();focus.focus({preventScroll:true});}
}
async function exportLog(copy){
  var state=logState, id=state.id;
  if(!id||state.exporting) return;
  state.exporting=true;
  updateLogActions();
  try{
    var result=await api("./api/logs/export?run="+id);
    if(copy){await copyLogText(result.text);toast("已复制脱敏诊断日志");}
    else{
      var a=document.createElement("a"), url=URL.createObjectURL(new Blob([result.text],{type:"text/plain;charset=utf-8"}));
      a.href=url;a.download="gaze-log-"+id+".txt";
      document.body.appendChild(a);a.click();a.remove();
      setTimeout(function(){URL.revokeObjectURL(url);},1000);
    }
  }catch(e){toast((copy?"复制":"下载")+"失败："+e.message);}
  finally{state.exporting=false;updateLogActions();}
}
$("logCopy").addEventListener("click",function(){exportLog(true);});
$("logDownload").addEventListener("click",function(){exportLog(false);});
$("logClear").addEventListener("click",function(){$("logClearDialog").showModal();});
$("logClearConfirm").addEventListener("click",async function(){
  if(!$("logClearDialog").open||this.disabled) return;
  logClearing=true;
  updateLogActions();
  try{
    await api("./api/logs/clear",{method:"POST",headers:{"Content-Type":"application/json"},body:"{}"});
    logClearing=false;
    selectLog("latest","");
    toast("运行日志已清空");
  }catch(e){logClearing=false;updateLogActions();toast("清空失败："+e.message);}
});
function refreshLogs(){
  loadLlmUsage();
  if(!logState.run) selectLog("latest",""); else loadLogPage(false);
  pollJob();
  clearInterval(logIdleTimer);
  logIdleTimer=setInterval(function(){
    if(S.view!=="logs") clearInterval(logIdleTimer);
    else if(!document.hidden&&!jobPolling) pollJob();
  },6000);
}
/* ---------------- 自绘日期区间日历 ----------------
   语义：只保留「最近两次点击」——
   点1 = 开始；点2 = 结束（自动按大小排序）；
   点3 顶掉点1（点2 变开始，点3 变结束），依此类推。 */
var RP = { y: 0, m: 0, clicks: [] };

function rpPad(n) { return (n < 10 ? "0" : "") + n; }
function rpKey(y, m, d) { return y + "-" + rpPad(m + 1) + "-" + rpPad(d); }
function rpParse(s) {
  var p = (s || "").split("-");
  return p.length === 3 ? { y: +p[0], m: +p[1] - 1, d: +p[2] } : null;
}

/* 返回 [开始, 结束]（按日期先后排序，未选完时结束为空） */
function rpRange() {
  if (!RP.clicks.length) return ["", ""];
  if (RP.clicks.length === 1) return [RP.clicks[0], ""];
  var a = RP.clicks[0], b = RP.clicks[1];
  return a <= b ? [a, b] : [b, a];
}

function rpDayCount() {
  var r = rpRange(), a = r[0], b = r[1];
  if (!a) return 0;
  if (!b || b === a) return 1;
  return Math.max(1, Math.round((new Date(b) - new Date(a)) / 86400000));
}

function rpLabel() {
  var r = rpRange(), a = r[0], b = r[1];
  if (!a) return "选择日期区间";
  if (!b || b === a) return a + "（单日）";
  return a + " 00:00 → " + b + " 00:00（" + rpDayCount() + " 天）";
}

/* 实际会生成的日期列表预览 */
function rpPreview() {
  var r = rpRange(), a = r[0], b = r[1];
  if (!a) return "还没有选择日期";
  var days = rpDayCount();
  var first = a;
  var last;
  if (!b || b === a) {
    last = a;
  } else {
    last = shiftDay(a, Math.min(days,60)-1);
  }
  var tip = "将生成 " + Math.min(days,60) + " 天：" + (days > 1 ? first + " … " + last : first);
  if (days > 60) tip += "（上限 60 天，超出部分会被截断）";
  return tip;
}

function rpRender() {
  $("rpTitle").textContent = RP.y + "年" + (RP.m + 1) + "月";
  var first = new Date(RP.y, RP.m, 1);
  var offset = (first.getDay() + 6) % 7;            // 周一为第一列
  var days = new Date(RP.y, RP.m + 1, 0).getDate();
  var r = rpRange(), a = r[0], b = r[1];
  var tk = S.today;
  var digest = {};
  (S.dates || []).forEach(function (d) { if (d.has_digest) digest[d.date] = true; });
  var html = "";
  for (var i = 0; i < offset; i++) html += '<span class="rp-day muted"></span>';
  for (var d = 1; d <= days; d++) {
    var k = rpKey(RP.y, RP.m, d);
    var cls = "rp-day";
    var future = k > tk;                     // 今天之后的都不允许选
    if (digest[k]) cls += " has-digest";     // 已有日报：加深底色
    if (a && b && k > a && k < b) cls += " inrange";
    if (k === a || k === b) cls += " edge";
    if (k === tk) cls += " today";
    if (future) cls += " disabled";
    html += '<button type="button" class="' + cls + '" data-day="' + k + '"' +
      (future ? " disabled" : "") + ">" + d + "</button>";
  }
  $("rpGrid").innerHTML = html;
  $("rangeTrigger").textContent = rpLabel();
  $("rpPreview").textContent = rpPreview();
  $("batchFrom").value = a || "";
  $("batchTo").value = a ? (b || a) : "";
}

/* 关键：只保留最近两次点击 */
function rpPick(k) {
  var today = S.today;
  if (k > today) return;                     // 未来日期不可选
  RP.clicks.push(k);
  if (RP.clicks.length > 2) RP.clicks.shift();
  rpRender();
}

function rpOpen() {
  var last = RP.clicks.length ? RP.clicks[RP.clicks.length - 1] : "";
  var base = rpParse(last && last <= S.today ? last : S.today);
  if(!base) return;
  RP.y = base.y;
  RP.m = base.m;
  $("rangePop").hidden = false;
  rpRender();
}

$("rangeTrigger").addEventListener("click", function (e) {
  e.stopPropagation();
  if ($("rangePop").hidden) rpOpen(); else $("rangePop").hidden = true;
});
$("rangePop").addEventListener("click", function (e) { e.stopPropagation(); });
document.addEventListener("click", function () {
  if (!$("rangePop").hidden) $("rangePop").hidden = true;
});
$("rpPrev").addEventListener("click", function () {
  RP.m--; if (RP.m < 0) { RP.m = 11; RP.y--; } rpRender();
});
$("rpNext").addEventListener("click", function () {
  var today = rpParse(S.today);
  if (!today || RP.y > today.y || (RP.y === today.y && RP.m >= today.m)) return;
  RP.m++; if (RP.m > 11) { RP.m = 0; RP.y++; } rpRender();
});
$("rpGrid").addEventListener("click", function (e) {
  var b = e.target.closest("button[data-day]");
  if (b) rpPick(b.dataset.day);
});
$("rpClear").addEventListener("click", function () {
  RP.clicks = []; rpRender();
});
$("rpToday").addEventListener("click", function () {
  if(!S.today) return;
  RP.clicks = [S.today]; rpOpen();
});

(function bindStatRange(){
  var pop = $("statRangePop");
  if (!pop) return;
  pop.addEventListener("click", function (e) { e.stopPropagation(); });
  document.addEventListener("click", function () { if (pop && !pop.hidden) pop.hidden = true; });
  // 浮层是 position:fixed，页面一滚就会"定在原地"，所以滚动/缩放时直接收起
  var close = function () { if (pop && !pop.hidden) pop.hidden = true; };
  window.addEventListener("scroll", close, { passive: true, capture: true });
  window.addEventListener("resize", close);
  pop.addEventListener("click", function (e) {
    var nav = e.target.closest("[data-srn]");
    if (nav) {
      SR.m += Number(nav.dataset.srn);
      if (SR.m < 0) { SR.m = 11; SR.y--; }
      if (SR.m > 11) { SR.m = 0; SR.y++; }
      srRender();
      return;
    }
    var day = e.target.closest("button[data-sday]");
    if (day) { srPick(day.dataset.sday); return; }
  });
  $("srClear").addEventListener("click", function () { SR.clicks = []; srRender(); });
  $("srToday").addEventListener("click", function () {
    var today = S.today || new Date().toISOString().slice(0, 10);
    var from = shiftDay(today, -6);
    SR.clicks = [from, today];
    srRender();
    TREND.customFrom = from; TREND.customTo = today; TREND.range = "custom";
    pop.hidden = true;
    renderTrend();
  });
})();

// A preview token belongs only to the displayed file; never persist tokens or passwords.
var backupState={allowed:false,busy:false,epoch:0,token:null};
var backupScopes={all:"数据和设置",data:"数据",settings:"设置",database:"数据库",compact:"数据库和设置"};
function backupSize(n){
  if(!Number.isFinite(n)) return "暂不可用";
  if(n<1024) return n+" B";
  var i=Math.min(4,Math.floor(Math.log2(n)/10));
  return Number((n/Math.pow(1024,i)).toFixed(2))+" "+["B","KiB","MiB","GiB","TiB"][i];
}
function resetBackupDownload(){
  clearTimeout(backupState.expiry);
  $("backupDownload").hidden=true;
  $("backupDownload").removeAttribute("href");
  $("backupCreateMsg").textContent="";
}
function resetBackupPreview(){
  var dialog=$("backupConfirmDialog");
  if(dialog.open) dialog.close();
  backupState.token=null;
  $("backupPreview").hidden=true;
  $("backupInspectMsg").textContent="";
}
function leaveBackup(){
  backupState.epoch++;
  backupState.allowed=false;
  $("backupControls").disabled=true;
  $("backupPassword").value=$("backupUnlock").value=$("backupFile").value="";
  resetBackupDownload();
  resetBackupPreview();
}
async function enterBackup(){
  var epoch=++backupState.epoch;
  backupState.info=null;
  $("backupStorage").hidden=true;
  $("backupEstimate").textContent="";
  backupState.allowed=false;
  $("backupControls").disabled=true;
  $("backupStatus").textContent="正在检查备份权限…";
  try{
    var status=await api("./api/backup/status",{cache:"no-store",redirect:"error"});
    if(epoch!==backupState.epoch) return;
    backupState.allowed=status.allowed===true&&!!status.sizes;
    if(backupState.allowed && status.sizes){
      backupState.info=status;
      $("backupDbSize").textContent=backupSize(status.sizes.database);
      $("backupLimits").textContent=status.streaming===true?
        "磁盘可用 "+backupSize(status.free_bytes)+"。创建和恢复需要额外的临时空间，请留在此页等待处理。":
        "旧版服务：展开后最多 "+backupSize(status.max_expanded_bytes)+"，文件最多 "+backupSize(status.max_archive_bytes)+"。";
      $("backupStorage").hidden=false;
    }
    $("backupStatus").textContent=backupState.allowed?(status.rationale||""):(status.reason||"当前账户不可备份或恢复。");
    var allowedScopes=status.scopes||[];
    Array.from($("backupScope").options).forEach(function(option){option.disabled=!allowedScopes.includes(option.value);});
    if(!allowedScopes.includes($("backupScope").value)) $("backupScope").value=allowedScopes.includes("compact")?"compact":allowedScopes.includes("data")?"data":allowedScopes[0]||"";
    backupSyncScope();
    $("backupControls").disabled=!backupState.allowed||backupState.busy;
  }catch(e){if(epoch===backupState.epoch) $("backupStatus").textContent="无法检查备份权限："+e.message;}
}
function beginBackup(){
  if(!backupState.allowed||backupState.busy) return false;
  backupState.busy=true;
  $("backupControls").disabled=true;
  return true;
}
function finishBackup(){
  backupState.busy=false;
  $("backupControls").disabled=!backupState.allowed;
}
async function backupRequest(path,options,message){
  var epoch=backupState.epoch, active=true, timer, id;
  async function poll(){
    if(!active||epoch!==backupState.epoch) return;
    try{
      var p=await api("./api/backup/progress?id="+id,{cache:"no-store",redirect:"error"});
      if(!active||epoch!==backupState.epoch) return;
      var format=p.unit==="steps"?String:backupSize;
      if(p.stage) $(message).textContent=p.stage+"…"+(p.total>0?" "+format(p.done)+" / "+format(p.total)+" · "+Math.min(100,Math.floor(p.done*100/p.total))+"%":p.done>0?" "+format(p.done):"");
    }catch(ignore){/* 进度不可用时等待主请求，不能重试写操作。 */}
    if(active&&epoch===backupState.epoch) timer=setTimeout(poll,1200);
  }
  if(backupState.info.streaming===true&&window.crypto&&window.crypto.getRandomValues){
    id=Array.from(window.crypto.getRandomValues(new Uint8Array(16)),function(n){return n.toString(16).padStart(2,"0");}).join("");
    options.headers["X-Gaze-Operation"]=id;
    timer=setTimeout(poll,600);
  }
  try{return await api(path,options);}
  finally{active=false;clearTimeout(timer);}
}
function backupSyncScope(){
  var scope=$("backupScope").value;
  var info=backupState.info, compact=scope==="database"||scope==="compact";
  $("backupCredentials").disabled=scope==="data"||scope==="database";
  if($("backupCredentials").disabled) $("backupCredentials").checked=false;
  var hint=$("backupEstimate"), exceeded=false, text="";
  if(info && scope!=="settings"){
    var s=info.sizes, sizes=compact?[s.database]:[s.database,s.cache,s.exports];
    text=compact?"保留观看记录和总结，不含缓存和导出文件。":"包含数据库、缓存和导出文件。";
    if(sizes.every(Number.isFinite)){
      var bytes=sizes.reduce(function(a,b){return a+b;},0);
      text+="所选数据约 "+backupSize(bytes)+"（未计设置和备份说明）。";
      exceeded=info.streaming!==true&&bytes>=info.max_expanded_bytes;
      if(info.streaming===true&&Number.isFinite(info.free_bytes)&&bytes>=info.free_bytes) text+="可用空间可能不足，请先检查存储空间。";
      if(exceeded) text+=s.database>=info.max_expanded_bytes?"数据库已达到展开上限，请先保留原数据库，使用文件级备份。":"已达到展开上限，请改选「"+(scope==="all"?"数据库和设置":"仅数据库")+"」。";
    }else text+="部分大小暂不可用，以创建结果为准。";
  }
  hint.textContent=text;
  hint.classList.toggle("warn",exceeded);
  $("backupCreate").disabled=exceeded||!scope||!info;
}
backupSyncScope();
$("backupScope").addEventListener("change",function(){
  resetBackupDownload();
  backupSyncScope();
});
// 仅兼容有明确文件上限的旧服务；新版失败时绝不回退到整包读取。
async function legacyBackup(options,epoch){
  var r=await fetch("./api/backup/create",options);
  if(!r.ok){var err=await r.json();throw new Error(err.error||("HTTP "+r.status));}
  var blob=await r.blob();
  if(epoch!==backupState.epoch) return;
  var url=URL.createObjectURL(blob), a=document.createElement("a");
  var filename=/filename="?([\w.\-]+)"?/i.exec(r.headers.get("Content-Disposition")||"");
  a.href=url;a.download=filename?filename[1]:"gaze-backup.gazebak";
  document.body.appendChild(a);a.click();a.remove();
  setTimeout(function(){URL.revokeObjectURL(url);},30000);
  $("backupCreateMsg").textContent="已请求下载，请检查浏览器下载列表。";
}
$("backupCreate").addEventListener("click",async function(){
  if(backupState.busy||!backupState.allowed||this.disabled) return;
  resetBackupDownload();
  var password=$("backupPassword").value, credentials=$("backupCredentials").checked;
  if(credentials&&!password){$("backupCreateMsg").textContent="包含凭据时必须设置加密口令。";$("backupPassword").focus();return;}
  if(!beginBackup()) return;
  $("backupPassword").value="";
  var epoch=backupState.epoch;
  $("backupCreateMsg").textContent="正在打包…";
  try{
    var options={method:"POST",redirect:"error",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({scope:$("backupScope").value,credentials:credentials,password:password})};
    if(backupState.info.streaming!==true){
      if(!(backupState.info.max_archive_bytes>0)) throw new Error("无法确认服务版本，请刷新页面。");
      await legacyBackup(options,epoch);return;
    }
    var r=await backupRequest("./api/backup/prepare",options,"backupCreateMsg");
    if(epoch!==backupState.epoch) return;
    if(r.ok!==true||typeof r.token!=="string"||!r.token) throw new Error("下载链接无效，请重新创建。");
    var link=$("backupDownload");
    link.href="./api/backup/download?token="+encodeURIComponent(r.token);
    link.hidden=false;
    $("backupCreateMsg").textContent="已生成 "+backupSize(r.size)+"。请检查浏览器下载列表。链接仅可用一次，10 分钟内有效，请勿分享；失效或中断请重新创建。";
    backupState.expiry=setTimeout(function(){resetBackupDownload();$("backupCreateMsg").textContent="链接已过期，如需再次下载请重新创建。";},600000);
    link.click();
  }catch(e){if(epoch===backupState.epoch) $("backupCreateMsg").textContent="创建失败："+backupError(e,password);}
  finally{finishBackup();}
});
function backupError(e,password){
  var msg=String(e.message||"请求失败");
  if(e instanceof URIError) return "口令包含无法编码的字符。";
  if(password){
    var encoded;
    try{encoded=encodeURIComponent(password);}catch(ignore){}
    if(msg.includes(password)||(encoded&&msg.includes(encoded))) return "请检查备份口令。";
  }
  return msg;
}
$("backupFile").addEventListener("change",function(){$("backupUnlock").value="";resetBackupPreview();});
$("backupUnlock").addEventListener("input",resetBackupPreview);
$("backupInspect").addEventListener("click",async function(){
  resetBackupPreview();
  var file=$("backupFile").files[0],password=$("backupUnlock").value;
  if(!file){$("backupInspectMsg").textContent="请先选择备份文件。";return;}
  if(!beginBackup()) return;
  var epoch=backupState.epoch;
  $("backupUnlock").value="";
  $("backupInspectMsg").textContent="正在上传并校验备份…";
  try{
    var result=await backupRequest("./api/backup/preview",{method:"POST",redirect:"error",headers:{"Content-Type":"application/octet-stream",
      "X-Gaze-Backup-Password":encodeURIComponent(password)},body:file},"backupInspectMsg");
    if(epoch!==backupState.epoch) return;
    var m=result.manifest;
    if(!m||!Object.keys(backupScopes).includes(m.scope)||!result.token) throw new Error("预览响应无效");
    backupState.dbOnly=m.scope==="compact"||m.scope==="database";
    $("backupDataLabel").textContent=backupState.dbOnly?"数据库（保留当前缓存和导出文件）":"数据";
    $("backupScopeText").textContent=backupScopes[m.scope];
    $("backupCreated").textContent=m.created_at||"未知";
    $("backupVersion").textContent=m.app_version||"未知";
    $("backupEncrypted").textContent=m.encrypted?"已加密":"未加密";
    $("backupHasCredentials").textContent=m.credentials?"是":"否";
    $("backupExpanded").textContent=Number.isFinite(m.total_bytes)?"展开后 "+backupSize(m.total_bytes)+"，共 "+m.entry_count+" 项。恢复时另需暂存空间，旧文件会留作回滚副本。":"";
    var available=result.restorable_parts||[];
    var hasData=available.some(function(part){return ["database","cache","exports"].includes(part);});
    var hasSettings=available.includes("settings");
    $("backupDataPart").checked=hasData;$("backupDataPart").disabled=!hasData;
    $("backupSettingsPart").checked=hasSettings;$("backupSettingsPart").disabled=!hasSettings;
    backupState.token=result.token;
    $("backupPreview").hidden=false;$("backupInspectMsg").textContent="校验完成，尚未恢复。预览失效后请重新上传。";
  }catch(e){if(epoch===backupState.epoch) $("backupInspectMsg").textContent="预览失败："+backupError(e,password);}
  finally{finishBackup();}
});
function backupSelectedParts(){
  var parts=[];
  if($("backupDataPart").checked&&!$("backupDataPart").disabled) parts.push(backupState.dbOnly?"database":"data");
  if($("backupSettingsPart").checked&&!$("backupSettingsPart").disabled) parts.push("settings");
  return parts;
}
$("backupRestore").addEventListener("click",function(){
  var dialog=$("backupConfirmDialog");
  if(dialog.open||!backupState.token||!backupState.allowed||backupState.busy) return;
  var parts=backupSelectedParts();
  if(!parts.length){$("backupInspectMsg").textContent="请至少选择一项要恢复的内容。";return;}
  var names=parts.map(function(p){return backupScopes[p];}).join("和");
  $("backupConfirmText").textContent="恢复会用此备份覆盖当前的"+names+"。";
  dialog.showModal();
});
$("backupConfirmCancel").addEventListener("click",function(){$("backupConfirmDialog").close();});
$("backupConfirmApply").addEventListener("click",async function(){
  if(!$("backupConfirmDialog").open||!backupState.token) return;
  var parts=backupSelectedParts();
  if(!parts.length||!beginBackup()) return;
  var names=parts.map(function(p){return backupScopes[p];}).join("和");
  var token=backupState.token,epoch=backupState.epoch;
  resetBackupPreview();
  $("backupInspectMsg").textContent="正在恢复，请勿关闭页面…";
  try{
    var r=await backupRequest("./api/backup/restore",{method:"POST",redirect:"error",headers:{"Content-Type":"application/json"},body:JSON.stringify({token:token,parts:parts})},"backupInspectMsg");
    if(r.ok!==true) throw new Error("未收到恢复成功确认");
    storageFreshUntil=0;
    toast("恢复完成");loadState();
    if(epoch!==backupState.epoch) return;
    $("backupInspectMsg").textContent="已恢复："+names+"。";
    $("backupFile").value="";
    resetBackupDownload();
    if(backupState.allowed) await enterBackup();
  }catch(e){if(epoch===backupState.epoch) $("backupInspectMsg").textContent="恢复未确认："+e.message+"。请检查当前内容，重新预览后再试。";}
  finally{finishBackup();}
});

var storageBoxes=[],storageBusy=false,storagePlan=null,storageEpoch=0;
// Only reuse display data. Preview and deletion always recheck the filesystem.
var storageFreshUntil=0;
function enterStorage(){
  if(Date.now()>=storageFreshUntil) return loadStorage();
}
function spacePanel(kind,open){
  var panel=$(kind+'Options');
  if(open&&!panel.open) panel.showModal();
  if(!open&&panel.open) panel.close();
}
['storage','report'].forEach(function(kind){
  $(kind+'Manage').onclick=function(){
    if(storageBusy) return;
    if(kind==='report'){$('reportDays').value=reportSavedDays;$('reportMsg').textContent='';}
    else{$('storagePlanMsg').textContent='';storageBoxes.forEach(function(b){b.checked=false;});storageSelection();}
    spacePanel(kind,true);
  };
  $(kind+'Close').onclick=function(){spacePanel(kind,false);};
});
var reportSavedDays=30,spaceStats=null,spaceKeys=['App','Cache','Reports'];
function highlightSpace(index){
  var info=spaceStats;
  if(!info) return;
  if(!info.valid) index=-1;
  spaceKeys.forEach(function(key,i){
    ['arc','legend','card'].forEach(function(prefix){$(prefix+key).classList.toggle('active-slice',i===index);});
    $('arc'+key).classList.toggle('fade-slice',index>=0&&i!==index);
  });
  $('storageTotal').textContent=backupSize(index<0?info.total:info.values[index]);
  $('spaceLabel').textContent=index<0?'观己已用空间':['应用数据','可清理缓存','日报导出'][index];
  var part=info.shares[index];
  $('storageRatio').textContent=index<0?info.ratio:part>0&&part<0.1?'占比不足 0.1%':'占观己 '+Number(part.toFixed(1))+'%';
}
spaceKeys.forEach(function(key,i){
  ['arc','legend','card'].forEach(function(prefix){
    var el=$(prefix+key);
    el.addEventListener('pointerenter',function(){highlightSpace(i);});
    el.addEventListener('pointerleave',function(){highlightSpace(-1);});
    el.addEventListener('focusin',function(){highlightSpace(i);});
    el.addEventListener('focusout',function(){highlightSpace(-1);});
  });
});
$('reportExport').onclick=function(){
  var recent=(S.dates||[]).find(function(row){return row.has_digest;});
  var chosen=currentDate()||(recent&&recent.date)||S.yesterday||S.today||'';
  $('reportDate').value=chosen;
  reportRangeMode=false;reportStart=reportEnd='';syncReportRange();
  $('reportDownload').showModal();
};
var reportRangeMode=false,reportStart='',reportEnd='',reportCount=1;
function syncReportRange(){
  $('reportSingle').setAttribute('aria-pressed',String(!reportRangeMode));
  $('reportRange').setAttribute('aria-pressed',String(reportRangeMode));
  $('reportSpan').hidden=!reportRangeMode;
  $('reportDownloadMsg').textContent='';
  reportCount=reportRangeMode?(reportEnd?Math.max(1,(Date.parse(reportEnd)-Date.parse(reportStart))/86400000):0):1;
  $('reportDateText').textContent=reportRangeMode?(reportStart?reportStart+' → '+(reportEnd||'选择结束日期'):'选择起止日期'):$('reportDate').value||'选择日期';
  $('reportSpan').textContent=!reportEnd?'结束日不计入，最多 60 天':reportCount>60?'超过 60 天，请重新选择':
    reportCount===1?'仅导出 '+reportStart:'导出 '+reportStart+' 至 '+new Date(Date.parse(reportEnd)-86400000).toISOString().slice(0,10)+' · '+reportCount+' 天 ZIP';
  $('reportDownloadApply').disabled=$('reportDownloadMd').disabled=!reportCount||reportCount>60;
}
function setReportMode(range){
  if(reportRequest||range===reportRangeMode) return;
  if($('reportDatePick').getAttribute('aria-expanded')==='true') closeDayPick();
  reportRangeMode=range;reportStart=reportEnd='';syncReportRange();
}
$('reportSingle').onclick=function(){setReportMode(false);};
$('reportRange').onclick=function(){setReportMode(true);};
$('reportDownload').addEventListener('click',function(e){
  if(e.target!==this) return;
  var r=this.getBoundingClientRect();
  if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom) $('reportDownloadClose').click();
});
$('reportDatePick').onclick=function(event){
  event.stopPropagation();
  if(dayPickMode==='report') closeDayPick();
  else openDayPick({mode:'report'});
};
$('reportDownload').addEventListener('cancel',function(event){
  if(dayPickMode==='report'){event.preventDefault();closeDayPick();$('reportDatePick').focus();}
});
$('reportDownloadClose').onclick=function(){closeDayPick();$('reportDownload').close();};
var reportRequest=null;
$('reportDownload').addEventListener('close',function(){
  if(this.open) return;
  if(dayPickMode==='report') closeDayPick();
  if(reportRequest) reportRequest.abort();
});
$('reportDownloadApply').onclick=$('reportDownloadMd').onclick=async function(){
  if(reportRequest||!$('reportDownload').open||this.disabled) return;
  var date=reportRangeMode?reportStart:$('reportDate').value,format=this===$('reportDownloadMd')?'md':'html';
  if(!/^\d{4}-\d{2}-\d{2}$/.test(date)){$('reportDownloadMsg').textContent='日期格式应为 YYYY-MM-DD。';return;}
  reportRequest=new AbortController();
  $('reportSingle').disabled=$('reportRange').disabled=$('reportDatePick').disabled=true;
  $('reportDownloadApply').disabled=$('reportDownloadMd').disabled=true;
  $('reportDownloadMsg').textContent='正在准备日报…';
  try{
    if(reportCount>1){
      var zip=await api('./api/report/prepare',{method:'POST',redirect:'error',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({from:reportStart,to:reportEnd,format:format}),signal:reportRequest.signal});
      if(reportRequest.signal.aborted||!$('reportDownload').open) return;
      if(!zip.token||!zip.count) throw new Error('没有可导出的日报');
      var file=document.createElement('a');file.href='./api/report/download?token='+encodeURIComponent(zip.token);
      file.download='';file.rel='noreferrer';file.click();
      if(zip.missing.length) $('reportDownloadMsg').textContent='已打包 '+zip.count+' 天，跳过 '+zip.missing.length+' 天。缺失日期见压缩包内清单。';
      else $('reportDownload').close();
      return;
    }
    var response=await fetch('./api/report?date='+encodeURIComponent(date)+'&download='+format,{cache:'no-store',redirect:'error',signal:reportRequest.signal});
    if(!response.ok) throw new Error(response.status===404?'这一天没有日报，请选择其他日期。':'无法下载，请检查登录状态后重试。');
    var blob=await response.blob();
    if(reportRequest.signal.aborted||!$('reportDownload').open) return;
    var link=document.createElement('a');link.href=URL.createObjectURL(blob);link.download='gaze-'+date+'.'+format;
    link.click();setTimeout(function(){URL.revokeObjectURL(link.href);},30000);
    $('reportDownload').close();
  }catch(e){if(!reportRequest.signal.aborted) $('reportDownloadMsg').textContent=e.message;}
  finally{reportRequest=null;$('reportSingle').disabled=$('reportRange').disabled=$('reportDatePick').disabled=false;$('reportDownloadApply').disabled=$('reportDownloadMd').disabled=false;}
};
function storageRing(total,cache,reports,capacity){
  var valid=Number.isFinite(total)&&Number.isFinite(cache)&&Number.isFinite(reports)&&cache>=0&&reports>=0&&total>=cache+reports;
  var values=valid?[total-cache-reports,cache,reports]:[0,0,0];
  $('storageAppSize').textContent=valid?backupSize(values[0]):'—';
  $('storageReportSize').textContent=backupSize(reports);
  $('storagePotential').textContent=Number.isFinite(cache)?backupSize(cache):'—';
  $('storageLegend').hidden=!valid;
  var ratio=Number.isFinite(capacity)&&capacity>0&&Number.isFinite(total)?total*100/capacity:null;
  $('storageRatio').textContent=ratio!==null&&ratio<=100?(ratio>0&&ratio<0.1?'占磁盘不足 0.1%':'约占磁盘 '+Number(ratio.toFixed(1))+'%'):'';
  // Round caps extend the stroke by 30 / (2π × 102). Tiny slices use flat ends instead.
  var shares=values.map(function(v){return total>0?v*100/total:0;});
  spaceStats={valid:valid,total:total,values:values,shares:shares,ratio:$('storageRatio').textContent};
  highlightSpace(-1);
  var round=shares.every(function(n){return !n||n>6;});
  var offset=0;
  ['arcApp','arcCache','arcReports'].forEach(function(id,i){
    var arc=$(id),n=shares[i],gap=n===100?0:round?5.6:Math.min(.65,n/4);
    arc.setAttribute('visibility',n?'visible':'hidden');
    arc.setAttribute('stroke-linecap',round?'round':'butt');
    arc.setAttribute('stroke-dasharray',Math.max(0,n-gap)+' 100');
    arc.setAttribute('stroke-dashoffset',String(-offset-gap/2));
    offset+=n;
  });
}
function leaveStorage(){
  highlightSpace(-1);
  storageEpoch++;
  storagePlan=null;
  spacePanel('storage',false);spacePanel('report',false);
  storageBoxes.forEach(function(box){box.checked=false;});
  storageSelection();
  if($("storageDialog").open) $("storageDialog").close();
}
function renderStorage(result){
  storageBoxes=[];
  $("storageCategories").replaceChildren();
  var inv=result.inventory, categories=inv?inv.categories:["database","cache","exports"].map(function(key,i){
    return {key:key,bytes:result.sizes[key]};
  });
  var total=0,reports=0;
  categories.forEach(function(c){
    total+=Number.isFinite(c.bytes)?c.bytes:NaN;
    if(c.key==='exports') reports=c.bytes;
    if(c.cleanable!==true) return;
    var available=Number.isFinite(c.eligible_count)?c.eligible_count:c.count;
    var selectable=result.can_clear===true&&c.cleanable===true&&available>0;
    var row=document.createElement(selectable?"label":"div"), title=document.createElement("span");
    row.className="storage-row";
    if(selectable){
      var box=document.createElement("input");
      box.type="checkbox";box.value=c.key;box.dataset.bytes=Number.isFinite(c.eligible_bytes)?c.eligible_bytes:c.bytes;
      box.dataset.impact=c.label+(c.note?"："+c.note:"");
      box.addEventListener("change",storageSelection);
      storageBoxes.push(box);title.append(box);
    }
    title.append(c.label);
    var note=document.createElement("small"), size=document.createElement("strong");
    note.textContent=(Number.isFinite(available)?available+" 项 ":"")+(c.note||"");
    title.append(note);size.textContent=backupSize(Number.isFinite(c.eligible_bytes)?c.eligible_bytes:c.bytes);
    row.append(title,size);$("storageCategories").append(row);
  });
  $("storageTotal").textContent=backupSize(total);
  storageRing(total,inv?inv.reclaimable_bytes:null,reports,inv&&inv.total_bytes);
  $('reportPolicy').textContent=result.retention_days?'保留最近 '+result.retention_days+' 天的日报原件':'永久保留日报原件';
  if(!storageBoxes.length) spacePanel('storage',false);
  if(!result.can_clear) spacePanel('report',false);
  $("storageDisk").textContent=inv?"磁盘可用 "+backupSize(inv.free_bytes)+" / 总容量 "+backupSize(inv.total_bytes):"仅统计数据库、缓存和导出文件。";
  $("storageOther").textContent=!inv?"":inv.skipped?"统计跳过 "+inv.skipped+" 项，未计入占用。":"";
}
function storageSelection(){
  var picked=storageBoxes.filter(function(b){return b.checked&&!b.disabled;});
  var size=picked.reduce(function(n,b){return n+Number(b.dataset.bytes);},0);
  $("storageClear").disabled=storageBusy||!picked.length;
  $('storageManage').disabled=storageBusy||!storageBoxes.some(function(b){return !b.disabled;});
  $('reportManage').disabled=storageBusy||$('reportSave').disabled;
  $("storageClear").textContent="预览清理"+(picked.length?"（"+backupSize(size)+"）":"");
  return picked;
}
async function loadStorage(message){
  if(storageBusy) return;
  storageFreshUntil=0;
  storageBusy=true;
  $("storageRefresh").disabled=$("storageClear").disabled=true;
  $('storageManage').disabled=$('reportManage').disabled=true;
  $("reportDays").disabled=$("reportSave").disabled=true;
  $("storageMsg").textContent=storageBoxes.length?"正在更新…":"正在统计…";
  storagePlan=null;
  storageBoxes.forEach(function(box){box.disabled=true;box.checked=false;});
  try{
    var result=await api("./api/storage",{cache:"no-store",redirect:"error"});
    renderStorage(result);
    storageFreshUntil=Date.now()+5*60*1000;
    $("reportDays").value=reportSavedDays=result.retention_days;
    $("reportDays").disabled=$("reportSave").disabled=result.can_clear!==true;
    $("storageMsg").textContent=message||(result.can_clear!==true?"清理需管理员权限或启用面板口令。":!storageBoxes.length?"暂无可清理项目。":"");
  }catch(e){$("storageMsg").textContent=(message||"")+"统计失败："+e.message;}
  finally{storageBusy=false;$("storageRefresh").disabled=false;storageSelection();}
}
async function saveReportDays(days){
  if(storageBusy) return;
  storageBusy=true;
  $("reportDays").disabled=$("reportSave").disabled=$("storageClear").disabled=$("storageRefresh").disabled=true;
  $("reportMsg").textContent="正在保存…";
  try{
    var r=await api("./api/storage/retention",{method:"POST",redirect:"error",headers:{"Content-Type":"application/json"},body:JSON.stringify({days:days})});
    spacePanel('report',false);
    $("reportMsg").textContent=days?"已保存。清理 "+r.removed+" 个文件，共 "+backupSize(r.bytes)+"。"+(r.failed?"另有 "+r.failed+" 项未能清理。":""):"已设为永久保留。";
  }catch(e){$("reportMsg").textContent="保存未确认："+e.message;}
  finally{storageBusy=false;await loadStorage($('reportMsg').textContent);}
}
$("reportDays").oninput=function(){$("reportMsg").textContent="";};
$("reportSave").onclick=function(){
  if(storageBusy||!$("reportDays").reportValidity()) return;
  var days=$("reportDays").valueAsNumber;
  if(!days) return saveReportDays(0);
  $("reportDialog").dataset.days=days;
  $("reportPrompt").textContent="仅保留含今天在内的近 "+days+" 天。更早的日报导出文件会立即删除，无法撤销。观看记录、AI 总结和趋势数据会保留。";
  $("reportDialog").showModal();
};
$("reportCancel").onclick=function(){$("reportDialog").close();};
$("reportApply").onclick=function(){
  if(!$("reportDialog").open) return;
  $("reportDialog").close();
  saveReportDays(Number($("reportDialog").dataset.days));
};
$("storageRefresh").onclick=function(){loadStorage();};
$("storageBackup").onclick=function(){document.querySelector('[data-stab="backup"]').click();};
$("backupManage").onclick=function(){document.querySelector('[data-stab="storage"]').click();};
$("storageClear").onclick=async function(){
  var selected=storageSelection(),epoch=storageEpoch;
  if(storageBusy||!selected.length||$("storageDialog").open) return;
  var kinds=selected.map(function(b){return b.value;});
  storageBusy=true;storagePlan=null;
  storageBoxes.forEach(function(b){b.disabled=true;});
  $("storageClear").disabled=$("storageRefresh").disabled=$("reportSave").disabled=true;
  $('storagePlanMsg').textContent='正在核对文件…';
  try{
    var plan=await api("./api/storage/plan",{method:"POST",redirect:"error",headers:{"Content-Type":"application/json"},body:JSON.stringify({kinds:kinds})});
    if(epoch!==storageEpoch) return;
    var s=plan.summary;
    if(plan.ok!==true||!plan.token||!s||!Number.isSafeInteger(s.count)||s.count<0||!Number.isFinite(s.bytes)||s.bytes<0||
       !Array.isArray(s.kinds)||s.kinds.some(function(k){return !kinds.includes(k);})||(s.count&&!s.kinds.length)) throw new Error("清单无效，请刷新后重试。");
    if(!s.count){$('storagePlanMsg').textContent='没有可删除的文件，请刷新。';return;}
    var impact=selected.filter(function(b){return s.kinds.includes(b.value);}).map(function(b){return b.dataset.impact;});
    $("storagePrompt").textContent=impact.join("\n")+"\n\n将永久删除 "+s.count+" 个文件，共 "+backupSize(s.bytes)+"。无法撤销，已变更的文件将跳过。";
    $('storagePlanMsg').textContent='';
    storagePlan=plan.token;
    $("storageDialog").showModal();
  }catch(e){$('storagePlanMsg').textContent='预览失败：'+e.message;}
  finally{
    storageBusy=false;
    if(epoch!==storageEpoch) await loadStorage("已取消预览，请重新选择。");
    else{
      storageBoxes.forEach(function(b){b.disabled=false;});
      $("storageRefresh").disabled=$("reportSave").disabled=false;storageSelection();
    }
  }
};
$('storageOptions').addEventListener('close',function(){storageEpoch++;storagePlan=null;});
$("storageDialog").oncancel=function(){storagePlan=null;};
$("storageCancel").onclick=function(){storagePlan=null;$("storageDialog").close();};
$("storageApply").onclick=async function(){
  if(storageBusy||!$("storageDialog").open||!storagePlan) return;
  var token=storagePlan;storagePlan=null;
  $("storageDialog").close();
  spacePanel('storage',false);
  storageBusy=true;
  storageBoxes.forEach(function(b){b.disabled=true;});
  $("storageClear").disabled=$("storageRefresh").disabled=$("reportSave").disabled=$("reportDays").disabled=true;
  $("storageMsg").textContent="正在清理…";
  var msg;
  try{
    var r=await api("./api/storage/execute",{method:"POST",redirect:"error",headers:{"Content-Type":"application/json"},body:JSON.stringify({token:token})});
    if(r.ok!==true) throw new Error("未收到清理确认");
    msg="已清理 "+r.removed+" 个文件，共 "+backupSize(r.bytes)+"。"+(r.failed?"失败 "+r.failed+" 项。":"")+(r.skipped?"跳过 "+r.skipped+" 项。":"");
  }catch(e){msg="清理未确认："+e.message+"。请核对后重新预览。";}
  finally{storageBusy=false;await loadStorage(msg);}
};

$("setTabs").addEventListener("click",function(e){
  var b=e.target.closest(".set-tab");
  if(!b) return;
  var k=b.getAttribute("data-stab");
  if(b.classList.contains("on")) return;
  document.querySelector(".set-savebar").hidden=k==="backup"||k==="storage";
  if(k==='about') document.querySelector('.set-savebar').hidden=true;
  if(k==="storage") enterStorage(); else leaveStorage();
  if(k==="backup") enterBackup(); else leaveBackup();
  document.querySelectorAll("#setTabs .set-tab").forEach(function(el){
    el.classList.toggle("on", el===b);
  });
  document.querySelectorAll("#view-settings .set-group").forEach(function(el){
    el.classList.toggle("on", el.getAttribute("data-sgroup")===k);
  });
  accountPanel.navigate();
});

$('view-settings').addEventListener('input',function(event){
  if(event.target.closest('#accountManual')) return;
  if(event.target.closest('[data-sgroup="basic"],[data-sgroup="digest"],[data-sgroup="network"],[data-sgroup="security"]')){
    $('saveMsg').textContent='有未保存的修改';
  }
});

function shiftDay(day,delta){
  return new Date(Date.parse(day)+delta*86400000).toISOString().slice(0,10);
}
function openBatch(date){
  if(job.running) return;
  var base=date||currentDate()||S.today;
  if(!base || !(S.today) || base>S.today){toast("暂未取得可用日期，请刷新后重试");return;}
  RP.clicks=[base];
  $("dayPop").hidden=true;
  $("batchHint").textContent="";
  $("batchModal").classList.add("on");
  rpOpen();
}
$("btnBatch").addEventListener("click",function(e){
  e.stopPropagation();
  if(job.running) askStop(); else openBatch();
});
document.addEventListener("click",function(e){
  if(e.target.closest("#btnFetchThis")){e.stopImmediatePropagation();openBatch();}
},true);

/* 主题筛选：点标签就地切换，不重绘整页、不改变滚动位置 */
function stepReel(delta){
  var current=$('report').querySelector('.reel-shot[aria-pressed=true]');
  if(!current||!S.digest) return;
  var next=delta<0?current.previousElementSibling:current.nextElementSibling;
  if(!next) return;
  var active=document.activeElement;
  screenItem(S.digest.items,Number(next.dataset.shot));
  if(active===current) next.focus({preventScroll:true});
  else if(active.disabled||!active.isConnected) ($('reelReader').hidden?next:$('reelReader')).focus({preventScroll:true});
}
$('report').addEventListener('keydown',function(e){
  if(!e.target.closest('.screening')||e.altKey||e.ctrlKey||e.metaKey||e.shiftKey) return;
  if(e.key==='Escape'&&!$('reelReader').hidden) $('report').querySelector('[data-read]').click();
  else if(e.key==='ArrowLeft'||e.key==='ArrowRight') stepReel(e.key==='ArrowLeft'?-1:1);
  else return;
  e.preventDefault();
});
var reelTouch=null;
$('report').addEventListener('touchstart',function(e){
  var stage=e.target.closest('.reel-stage');
  reelTouch=stage&&e.touches.length===1?{stage:stage,x:e.touches[0].clientX,y:e.touches[0].clientY}:null;
},{passive:true});
$('report').addEventListener('touchcancel',function(){reelTouch=null;});
$('report').addEventListener('touchend',function(e){
  var start=reelTouch;reelTouch=null;
  if(!start||!start.stage.isConnected||e.touches.length||!window.getSelection().isCollapsed) return;
  var dx=e.changedTouches[0].clientX-start.x,dy=e.changedTouches[0].clientY-start.y;
  if(Math.abs(dx)>56&&Math.abs(dx)>2*Math.abs(dy)) stepReel(dx<0?1:-1);
},{passive:true});
$("report").addEventListener('click',function(e){
  if(!S.digest) return;
  var control=e.target.closest('[data-shot],[data-step],[data-read],[data-list]');
  if(!control) return;
  if(control.hasAttribute('data-step')) return stepReel(Number(control.dataset.step));
  if(control.hasAttribute('data-shot')) return screenItem(S.digest.items,Number(control.dataset.shot));
  if(!control.hasAttribute('data-list')){
    var open=$('reelReader').hidden;
    var current=$('report').querySelector('.reel-shot[aria-pressed=true]');
    setReading(S.digest.items[Number(current.dataset.shot)],open);
    (open?$('reelReader'):$('report').querySelector('[data-read]')).focus({preventScroll:true});
    return;
  }
  var sec=$('itemsSec');
  if(S.filter.domain||S.filter.topic||S.filter.mode){
    S.filter.domain=S.filter.topic=S.filter.mode='';sec.innerHTML=itemsSectionHtml(S.digest);
  }
  sec.scrollIntoView({block:'start'});
});
document.addEventListener("click", function (e) {
  var chip = e.target.closest && (e.target.closest("[data-fd],[data-ft]")||e.target.closest('button[data-mode]'));
  var sec = document.getElementById("itemsSec");
  if (!chip || !sec || !sec.contains(chip)) return;
  if (chip.closest(".item-actions") || chip.closest("a")) return;
  e.preventDefault();
  if(chip.hasAttribute('data-mode')){S.filter.mode=chip.dataset.mode;S.filter.domain=S.filter.topic='';}
  if (chip.hasAttribute("data-fd")) {S.filter.domain = chip.getAttribute("data-fd");S.filter.topic=S.filter.mode='';}
  if (chip.hasAttribute("data-ft")) S.filter.topic = chip.getAttribute("data-ft");

  // 以筛选栏为锚点：内容高度变化时不移动视觉位置；
  // 若文档变短导致滚动被夹住，则把筛选栏贴到视口顶部，至少让用户看到结果开头。
  var barBefore = sec.querySelector(".filterbar");
  var left=barBefore?barBefore.scrollLeft:0;
  var prevTop = barBefore ? barBefore.getBoundingClientRect().top : null;
  var prevY = window.scrollY;
  sec.innerHTML = itemsSectionHtml(S.digest || {});
  var barAfter = sec.querySelector(".filterbar");
  if(barAfter){
    barAfter.scrollLeft=left;
    var chosen=barAfter.querySelector('button.on');
    if(chosen){
      chosen.focus({preventScroll:true});
      var pos=chosen.getBoundingClientRect(),bounds=barAfter.getBoundingClientRect();
      if(pos.left<bounds.left||pos.right>bounds.right) barAfter.scrollLeft+=pos.left-bounds.left-8;
    }
  }
  if (prevTop !== null && barAfter) {
    var delta = barAfter.getBoundingClientRect().top - prevTop;
    if (Math.abs(delta) > 1) window.scrollBy(0, delta);
  } else if (Math.abs(window.scrollY - prevY) > 1) {
    window.scrollTo(0, prevY);
  }
  if (Math.abs(window.scrollY - prevY) > 1) {
    var bar = sec.querySelector(".filterbar") || sec;
    window.scrollTo(0, Math.max(0, window.scrollY + bar.getBoundingClientRect().top - 12));
  }
});


$("batchClose").addEventListener("click",function(){
  $("batchModal").classList.remove("on");
});
$("batchModal").addEventListener("click",function(e){
  if(e.target===this) this.classList.remove("on");
});
$("btnBatchStart").addEventListener("click",function(){
  var from=$("batchFrom").value, to=$("batchTo").value;
  if(!from||!to){ $("batchHint").textContent="请填写起止日期"; return; }
  var force=$("batchForce").checked;
  $("btnBatchStart").disabled=true;
  $("batchHint").textContent="已提交，运行日志见下方…";
  api("./api/run",{method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({from:from,to:to,ingest:true,summarize:true,force:force})})
    .then(function(r){
      $("batchModal").classList.remove("on");
      setBusy({running:true,progress:{total:r.dates.length,current_date:r.dates[0]}});
      pollJob(true);
      switchView("logs");
      toast("任务已开始（"+r.dates.length+" 天）"+((r.skipped_future||[]).length?"；已跳过未来日期："+r.skipped_future.join("、"):""));
    })
    .catch(function(e){ $("batchHint").textContent="启动失败："+e.message; })
    .finally(function(){ $("btnBatchStart").disabled=false; });
});
function applyTheme(mode){
  if (mode === "dark") document.documentElement.setAttribute("data-theme", "dark");
  else document.documentElement.removeAttribute("data-theme");
  try { localStorage.setItem("gaze-theme", mode); } catch (e) {}
  S.themeDirty = (S.view !== "report");
  redrawChartsForTheme();
}

/* 深/浅色切换后，ECharts 用的是 canvas 里的旧配色，需要按当前页重绘一遍 */
function redrawChartsForTheme(){
  ecSweep();
  var charts=EC_INSTANCES.some(function(rec){
    return rec.chart && !rec.chart.isDisposed() && rec.el && rec.el.isConnected;
  });
  if(!charts) return;   /* 当前页没有图表（设置/日志页）就不重绘 */
  try {
    if (S.view === "trend" && typeof renderTrendBody === "function") renderTrendBody();
    else if (S.view === "profile") {
      if (S.profile && typeof drawProfile === "function") drawProfile(S.profile);
      else if (typeof renderProfile === "function") renderProfile();
    }
    else if (S.view === "report" && S.digest && typeof renderReport === "function") {
      S.themeDirty = false;
      renderReport(S.digest);
    }
  } catch (e) {}
}

$("btnTheme").addEventListener("click",function(){
  var isDark=document.documentElement.getAttribute("data-theme")==="dark";
  var next=isDark?"light":"dark";
  applyTheme(next); toast(next==="dark"?"已切换到深色":"已切换到浅色");
});
(function initTheme(){
  var q=new URLSearchParams(location.search);
  var forced=q.get("theme");
  if(forced==="dark"||forced==="light"){ applyTheme(forced); return; }
  var saved=null;
  try{saved=localStorage.getItem("gaze-theme");}catch(e){}
  if(saved) applyTheme(saved);
})();

function applySideCollapsed(collapsed){
  var app=document.querySelector(".app");
  if(!app) return;
  app.classList.toggle("side-collapsed",!!collapsed);
  var btn=$("btnSideToggle");
  if(btn){
    btn.title=collapsed?"展开侧栏":"收起侧栏";
    btn.setAttribute("aria-label",btn.title);
    btn.setAttribute("aria-expanded",collapsed?"false":"true");
  }
  try{localStorage.setItem("gaze-side-collapsed",collapsed?"1":"0");}catch(e){}
  setTimeout(function(){ window.dispatchEvent(new Event("resize")); },220);
}
if($("btnSideToggle")){
  $("btnSideToggle").addEventListener("click",function(){
    var app=document.querySelector(".app");
    applySideCollapsed(!(app && app.classList.contains("side-collapsed")));
  });
}
(function initSideCollapsed(){
  var saved=null;
  try{saved=localStorage.getItem("gaze-side-collapsed");}catch(e){}
  if(saved==="1") applySideCollapsed(true);
})();

(function initTopbarAutoHide(){
  var tb=document.querySelector(".topbar");
  if(!tb) return;
  var lastY=window.scrollY||document.documentElement.scrollTop||document.body.scrollTop||0;
  function onScroll(){
    var y=window.scrollY||document.documentElement.scrollTop||document.body.scrollTop||0;
    var pop=$("dayPop");
    if((pop && !pop.hidden) || y<=24){
      tb.classList.remove("topbar-hidden");
      lastY=y;
      return;
    }
    if(y>64 && y-lastY>10){
      tb.classList.add("topbar-hidden");
      lastY=y;
    }else if(lastY-y>6){
      tb.classList.remove("topbar-hidden");
      lastY=y;
    }
  }
  window.addEventListener("scroll",onScroll,{passive:true});
})();

/* B 站登录独立于设置草稿。候选身份只能由当前操作显式确认。 */
var accountPanel=(function(){
  var dialog=$('accountDialog'),qr=$('accountCode'),confirm=$('accountConfirm'),uidInput=$('accountUidInput');
  var status=null,revision=0,active=null,pollDelay=3200;
  function here(){return S.view==='settings'&&!!document.querySelector('[data-stab="basic"].on');}
  function message(text){$('accountMessage').textContent=text;}
  function feedback(text){$('accountFeedback').textContent=text;}
  // Never echo server/transport errors verbatim alongside login data.
  function failure(error,fallback){
    var text=String(error&&error.message||'');
    if(/扫码地址未通过/.test(text)) return '扫码地址未通过安全校验，请更新观己或使用手动配置。';
    if(/本机绘制二维码/.test(text)) return '本机无法生成二维码，请检查安装包或使用手动配置。';
    if(/无法使用扫码登录/.test(text)) return '暂时无法取得 B 站二维码，请稍后重试或使用手动配置。';
    if(/正忙|运行中|正在运行|稍后操作/.test(text)) return '面板正忙，请稍后再试。';
    if(/过期|超时失效/.test(text)) return '本次核对已过期，请重新开始。';
    if(/风控|限流|请求过多|限制访问/.test(text)) return '平台暂时限制访问，请稍后再试。';
    if(/网络|连接|请求超时/.test(text)) return '暂时无法连接，请检查网络后重试。';
    if(/不一致|不匹配|不同账号|历史归属/.test(text)) return '账号与本机历史不一致，请使用原账号。';
    if(/观看历史读取权限/.test(text)) return '账号已识别，但无法读取观看历史，未更换登录。';
    if(/挂载方式/.test(text)) return '无法写入，请检查数据目录权限和配置目录挂载方式。';
    if(/登录失效|登录已失效|未登录/.test(text)) return '登录已失效，请重新登录。';
    return fallback;
  }
  function request(route,body){
    var options={cache:'no-store',redirect:'error'};
    if(body){
      options.method='POST';options.headers={'Content-Type':'application/json'};
      options.body=JSON.stringify(body);
      if(route==='cancel') options.keepalive=true;
    }
    return api('./api/account/'+route,options);
  }
  function discard(token){if(token) request('cancel',{token:token}).catch(function(){});}
  function clearInputs(){ $('sessdata').value='';$('bilijct').value=''; }
  function render(){
    var admin=status&&status.admin===true,editable=admin&&status.managed===false;
    var configured=status&&status.configured===true,canQr=editable&&status.qr_available===true;
    $('accountQr').hidden=$('accountMobile').hidden=!canQr;
    $('accountQr').textContent=configured?'重新扫码':'扫码登录';
    $('accountCurrent').hidden=!(admin&&configured);
    $('accountCurrent').textContent=status&&status.owner_uid&&!status.legacy?'检查登录状态':'核对已有账号';
    $('accountLogout').hidden=!(editable&&configured);
    $('accountManual').hidden=!editable;
    $('sessdata').disabled=$('bilijct').disabled=$('accountCheck').disabled=!editable;
    $('accountRefresh').hidden=true;
    $('accountState').textContent=!status?'正在读取账号状态…':configured?'已配置登录信息':'未配置登录信息';
    var detail=[];
    if(status&&!admin) detail.push('请使用管理员账号，或启用面板口令后管理登录。');
    if(admin){
      if(status.managed) detail.push('登录由部署环境管理。');
      if(status.owner_uid) detail.push('历史归属 UID：'+status.owner_uid);
      else if(status.legacy) detail.push('已有历史待核对，请使用原账号。');
      else if(configured) detail.push('请先核对本人的账号。');
      if(editable&&!canQr) detail.push('扫码暂不可用，可手动配置。');
    }
    $('accountNote').textContent=detail.join(' ');
  }
  async function refresh(){
    if(!here()||active) return;
    var id=++revision;
    status=null;render();
    try{
      var data=await request('status');
      if(id!==revision||!here()) return;
      if(data.ok!==true) throw new Error();
      status=data;render();
      if(!status.admin||status.managed) clearInputs();
    }catch(_){
      if(id!==revision||!here()) return;
      $('accountState').textContent='暂时无法读取账号状态';$('accountRefresh').hidden=false;
    }
  }
  function hideQr(){qr.hidden=true;qr.removeAttribute('src');$('accountQrNote').hidden=true;}
  function finish(task,note){
    if(active!==task) return;
    active=null;clearTimeout(task.pollTimer);clearTimeout(task.expiryTimer);
    if(!task.committing) discard(task.token);
    hideQr();$('accountIdentity').hidden=true;uidInput.value='';
    $('accountName').textContent=$('accountUid').textContent='';
    confirm.hidden=confirm.disabled=true;$('accountCancel').disabled=false;
    if(dialog.open) dialog.close();
    message(note||'');
  }
  function cancel(){if(active&&!active.committing) finish(active);}
  function navigate(){
    if(here()) return refresh();
    revision++;cancel();status=null;render();message('');
  }
  function expired(task){
    if(active!==task||task.committing) return true;
    if(task.deadline&&Date.now()>=task.deadline){finish(task,'本次核对已过期，请重新开始。');return true;}
    return false;
  }
  function schedule(task){
    if(expired(task)||task.checking||task.uid||!task.token||document.hidden||!dialog.open||!here()) return;
    clearTimeout(task.pollTimer);
    task.pollTimer=setTimeout(function(){poll(task);},Math.max(0,task.next-Date.now()));
  }
  function candidate(task,data){
    if(typeof data.uid!=='string'||!/^[1-9]\d{0,23}$/.test(data.uid)) return finish(task,'未取得有效 UID，请重试。');
    if(status.owner_uid&&data.uid!==status.owner_uid) return finish(task,'账号与本机历史不一致，请使用原账号。');
    var legacy=!!data.legacy||!!status.legacy;
    task.uid=data.uid;task.proof=data.require_uid===true||(legacy&&data.require_uid!==false);
    hideQr();$('accountTitle').textContent='核对 B 站账号';
    feedback(task.proof?'本机没有可核对的原登录，请输入原账号 UID。无法确定请取消。':
      legacy?'已识别原登录账号。请确认本机历史属于下方账号，确认后将绑定该 UID。':
      !status.owner_uid?'请核对昵称和 UID，确认后这个历史库将绑定该账号。':
      task.method==='current'?'登录有效，账号与历史归属一致。':'账号与历史归属一致，确认后更新登录。');
    $('accountName').textContent=typeof data.name==='string'?data.name:'未提供昵称';
    // Do not invite users to copy a wrong candidate UID into the first-bind proof.
    $('accountUid').textContent=task.proof?'请从 B 站个人主页核实':task.uid;
    $('accountIdentity').hidden=false;$('accountProof').hidden=!task.proof;
    uidInput.value='';confirm.hidden=false;confirm.disabled=task.proof;
    confirm.textContent=legacy||!status.owner_uid?'确认绑定':task.method==='current'?'确认账号':'确认登录';
    if(task.proof&&!document.hidden) uidInput.focus();
  }
  async function poll(task){
    if(expired(task)||task.checking||task.uid||document.hidden||!dialog.open||!here()) return;
    task.checking=true;
    try{
      var data=await request('poll',{token:task.token});
      if(expired(task)) return;
      if(data.state==='confirm') return candidate(task,data);
      if(data.state==='scanned'){hideQr();feedback('已扫码，请在哔哩哔哩手机客户端确认。');}
      else if(data.state!=='waiting') return finish(task,'本次扫码未完成，请重新开始。');
    }catch(e){finish(task,failure(e,'本次扫码未通过核对，请检查网络和账号后重试。'));}
    finally{task.checking=false;task.next=Date.now()+pollDelay;schedule(task);}
  }
  async function start(method){
    if(!here()||active||!status||!status.admin||dialog.open) return;
    if((method!=='current'&&status.managed)||(method==='qr'&&!status.qr_available)||
       ((method==='current'||method==='logout')&&!status.configured)) return;
    var body={method:method};
    if(method==='manual'){
      body.sessdata=$('sessdata').value.trim();body.bili_jct=$('bilijct').value.trim();
      if(!body.sessdata){message('请填写本人的 SESSDATA 后再核对。');$('sessdata').focus();return;}
    }
    message('');var task=active={method:method};
    $('accountTitle').textContent=method==='logout'?'退出 B 站登录？':method==='qr'?'扫码登录哔哩哔哩':'核对 B 站账号';
    feedback(method==='logout'?'将移除观己保存的 B 站登录信息，停止后续同步。已有历史、日报和账号归属不变。':'正在连接哔哩哔哩…');
    confirm.hidden=confirm.disabled=method!=='logout';confirm.textContent='确认退出';
    dialog.showModal();
    if(method==='logout') return;
    try{
      var data=await request('start',body);
      if(active!==task){discard(data.token);return;}
      if(typeof data.token!=='string'||!data.token||!Number.isFinite(data.expires_in)||data.expires_in<=0) throw new Error();
      task.token=data.token;
      task.deadline=Date.now()+data.expires_in*1000;
      task.expiryTimer=setTimeout(function(){expired(task);},data.expires_in*1000);
      if(data.state==='confirm') return candidate(task,data);
      if(method!=='qr'||data.state!=='waiting'||typeof data.qr_svg!=='string'||!data.qr_svg) throw new Error();
      qr.src='data:image/svg+xml;base64,'+data.qr_svg;
      qr.hidden=$('accountQrNote').hidden=false;
      feedback('请用哔哩哔哩手机客户端扫一扫。');
      task.next=Date.now()+pollDelay;schedule(task);
    }catch(e){finish(task,failure(e,method==='qr'?'二维码加载失败，请稍后重试。':'未能核对账号，请检查网络、登录状态或本机历史归属。'));}
  }
  uidInput.oninput=function(){
    if(!active||!active.proof||active.committing) return;
    confirm.disabled=uidInput.value.trim()!==active.uid;
    $('accountUid').textContent=confirm.disabled?'请从 B 站个人主页核实':active.uid;
    feedback(uidInput.value&&confirm.disabled?'UID 尚不一致，请核对本人账号。':'请确认本机历史属于这个账号。');
  };
  confirm.onclick=async function(){
    var task=active;
    if(!task||expired(task)||!dialog.open||confirm.disabled) return;
    var logout=task.method==='logout';
    var uid=task.proof?uidInput.value.trim():task.uid;
    if(!logout&&(!task.token||!uid||uid!==task.uid)) return;
    task.committing=true;clearTimeout(task.expiryTimer);
    $('accountCancel').disabled=confirm.disabled=uidInput.disabled=true;
    feedback(logout?'正在退出…':'正在确认账号…');
    try{
      var result=await request(logout?'logout':'confirm',logout?{}:{token:task.token,uid:uid});
      if(result.ok!==true) throw new Error();
      if(logout||task.method==='manual') clearInputs();
      finish(task,logout?'已退出 B 站登录。':'账号已核对并保存。');
    }catch(e){task.committing=false;finish(task,failure(e,'操作结果未确认，请核对账号状态后再试。'));}
    finally{uidInput.disabled=false;refresh();}
  };
  $('accountQr').onclick=function(){start('qr');};
  $('accountCheck').onclick=function(){start('manual');};
  $('accountCurrent').onclick=function(){start('current');};
  $('accountLogout').onclick=function(){start('logout');};
  $('accountRefresh').onclick=refresh;$('accountCancel').onclick=cancel;
  dialog.addEventListener('cancel',function(event){event.preventDefault();cancel();});
  dialog.addEventListener('close',function(){if(!dialog.open) cancel();});
  dialog.addEventListener('click',function(e){
    if(e.target!==dialog) return;
    var r=dialog.getBoundingClientRect();
    if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom) cancel();
  });
  document.addEventListener('visibilitychange',function(){
    if(!active) return;
    if(document.hidden) clearTimeout(active.pollTimer);else schedule(active);
  });
  window.addEventListener('pagehide',function(){revision++;cancel();clearInputs();});
  window.addEventListener('pageshow',function(e){if(e.persisted) refresh();});
  return {navigate:navigate,refresh:refresh};
})();

/* 语音授权独立于普通设置和可导出的配置文件。 */
var speechSettings=(function initSpeech(){
  var dialog=$("speechDialog"), local=$("speechLocal"), online=$("speechOnline"), model=$("speechModel");
  var state=null,busy=false,timer=null,pending=false,confirmed=false,grant=$("speechGrant");
  function message(text){
    $("speechState").textContent=text;
    $("speechState").hidden=!text;
  }
  function controls(){
    var enabled=state&&state.admin&&!busy;
    local.disabled=model.disabled=!enabled;
    online.disabled=!enabled||!state.online_available;
    $("speechModelRow").hidden=!local.checked;
    $("speechDownload").textContent='模型约 '+(model.value==='tiny'?75:145)+' MB，另需运行库。首次准备请预留 1.3 GiB。';
    var needModel=enabled&&state.local&&local.checked&&state.model===model.value&&!state.ready;
    var needAudio=enabled&&state.online&&online.checked&&!state.audio_ready;
    $("speechPrepare").hidden=!(enabled&&!state.preparing&&(needModel||needAudio));
    $("speechPrepare").textContent=needModel?'下载并准备本地模型':'重试准备取音组件';
    $("speechAccept").disabled=!enabled||!$("speechAgree").checked||(pending&&online.checked&&!grant.checked);
    $("speechRevoke").disabled=busy;
  }
  function policy(saving){
    pending=!!saving;
    var accepted=state&&state.accepted, allow=state&&state.admin;
    $("speechAgree").checked=!!accepted;
    grant.checked=!!(state&&state.granted&&state.online);
    $("speechGrantRow").hidden=!allow||!state.online_available;
    $("speechAgreeRow").hidden=!allow||accepted;
    $("speechAccept").hidden=!allow;
    $("speechRevoke").hidden=!allow||!accepted;
    $("speechLater").textContent=accepted||!allow?'关闭':'暂不开启';
    $("speechDialogMsg").textContent=pending&&online.checked?'请单独确认在线转写授权，或关闭后取消勾选在线转写。':'';
    controls();
    if(!dialog.open) dialog.showModal();
    dialog.querySelector('.policy-body').scrollTop=0;
  }
  function display(next,reset){
    state=next;
    if(reset){local.checked=state.local;online.checked=state.online;model.value=state.model;}
    message(!state.admin?'仅管理员或启用面板口令后可更改。':state.error||
      (state.preparing?'正在准备转写组件…':state.local&&state.ready?'本地 CPU 转写已就绪':''));
    clearTimeout(timer);
    if(state.preparing) timer=setTimeout(function(){sync('status');},3000);
  }
  async function sync(route,body,first){
    if(busy) return;
    clearTimeout(timer);busy=true;controls();
    try{
      var opts=body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{cache:'no-store'};
      display(await api('./api/asr/'+route,opts),route!=='status'||first);
      if(route==='settings'&&dialog.open) dialog.close();
      if(first&&state.admin&&!state.accepted&&!document.querySelector('dialog[open]')){
        var seen=false;
        try{seen=localStorage.getItem('gaze-policy-seen')===state.version;localStorage.setItem('gaze-policy-seen',state.version);}catch(ignore){}
        if(!seen) policy(null);
      }
    }catch(e){
      message('转写状态更新失败，请刷新重试。');
      if(dialog.open) $("speechDialogMsg").textContent=$("speechState").textContent;
      if(state&&state.preparing) timer=setTimeout(function(){sync('status');},8000);
    }finally{busy=false;controls();}
  }
  function choices(accepted,enabled,send,which){
    return {version:state.version,accepted:accepted,online:send,local:enabled,model:which,recipient:send?state.recipient:''};
  }
  local.onchange=online.onchange=model.onchange=$("speechAgree").onchange=grant.onchange=controls;
  $("aboutPolicy").onclick=function(){policy(false);};
  $("speechLater").onclick=function(){dialog.close();};
  $("speechAccept").onclick=function(){
    if(!$("speechAgree").checked) return;
    if(pending){online.checked=grant.checked;dialog.close();confirmed=true;try{saveSettings();}finally{confirmed=false;}return;}
    sync('settings',choices(true,state.local,grant.checked,state.model));
  };
  $("speechRevoke").onclick=function(){sync('settings',choices(false,false,false,state.model));};
  $("speechPrepare").onclick=function(){sync('prepare',{});};
  sync('status',null,true);
  return {
    attach:function(body){
      if(!state||!state.admin) return true;
      if(online.checked===state.online&&local.checked===state.local&&model.value===state.model) return true;
      if(busy){$("saveMsg").textContent='请等待转写状态更新后重试';return false;}
      if(!confirmed&&(!state.accepted||(online.checked&&!state.granted))){policy(true);return false;}
      body.speech=choices(true,local.checked,online.checked,model.value);
      // 不用旧页面状态重新授予已在其他窗口撤回的在线权限。
      if(online.checked&&!confirmed) delete body.speech.recipient;
      busy=true;clearTimeout(timer);controls();return true;
    },
    saved:function(next){display(next,true);},
    unlock:function(){if(busy&&state){busy=false;controls();if(state.preparing){clearTimeout(timer);timer=setTimeout(function(){sync('status');},3000);}}}
  };
})();

/* 启动 */
loadState();
/* 回到页面时刷新已打开的趋势页，避免热力图停在旧数据。 */
(function refreshOnReturn(){
  function refreshTrend(){
    if (S.view !== "trend") return;
    api("./api/state", {cache: "no-store"}).then(function(st){
      if (st.today && S.today && st.today !== S.today) loadState();
      else if (S.view === "trend") loadTrendStats();
    }).catch(function(){ if (S.view === "trend") loadTrendStats(); });
  }
  document.addEventListener("visibilitychange", function(){
    if (!document.hidden) refreshTrend();
  });
  window.addEventListener("focus", refreshTrend);
})();
(function hashRoute(){
  var h=location.hash.replace("#","");
  if(h==="settings"||h==="trend"||h==="profile"||h==="logs") switchView(h);
})();
window.addEventListener("hashchange",function(){
  var h=location.hash.replace("#","");
  switchView((h==="settings"||h==="trend"||h==="profile"||h==="logs")?h:"report");
});
})();
