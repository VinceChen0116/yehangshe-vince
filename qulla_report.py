"""
qulla_report.py —— 选股结果的单文件 HTML（K 线图 + 突破位 + 平台），qulla_scan.py 调用
图的画法照他文章里的样子：日 K、10 / 20 / 50 日均线、成交量；另加突破位横线和平台底色。
"""
from __future__ import annotations

import json

_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Qullamaggie 选股</title>
<meta name="claude:search" content="美股选股结果页：按 Qullamaggie 的突破、EP 跳空、抛物线三种形态筛出的股票名单，每只一张日 K 线图，标出突破位、平台区间和 10 / 20 / 50 日均线，可按形态筛选。Stock screener watchlist with candlestick charts.">
<meta name="claude:search" content="美股选股结果页：按 Qullamaggie 的突破、EP 跳空、抛物线三种形态列出候选股票，每只配日 K 线图、10/20/50 日均线、突破位和平台区间，可按形态和状态筛选。Stock screener watchlist with candlestick charts.">
<link href="https://fonts.googleapis.com/css2?family=Schibsted+Grotesk:wght@400;500;700&display=swap" rel="stylesheet">
<style>
:root{color-scheme:light dark;--bg:light-dark(#e7e4df,#171513);--panel:light-dark(#fff,#221f1c);--ink:light-dark(#141210,#f1ede7);--mut:light-dark(#625c54,#a89f94);
--line:light-dark(#d2ccc3,#3a352f);--acc:light-dark(#c8371e,#ff7a5e);--up:light-dark(#1d7f6e,#3fb8a2);--dn:light-dark(#c8371e,#ef6a52);--m10:light-dark(#b8328f,#d0559f);--m20:light-dark(#a87400,#b98500);--m50:light-dark(#2f6fc9,#3987e5);--base:light-dark(#efeae1,#2c2823)}
:root[data-theme=light]{color-scheme:light}:root[data-theme=dark]{color-scheme:dark}
*{box-sizing:border-box;min-width:0}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.55 "Schibsted Grotesk","PingFang SC","Noto Sans SC","Microsoft YaHei",sans-serif;overflow-x:clip}
main,.in{max-width:1240px;margin:0 auto;padding:0 16px}
header{background:light-dark(#141210,#0d0c0b);color:#f6f2ec;padding:28px 0 24px}
h1{font-size:clamp(32px,5vw,48px);line-height:1.08;margin:0 0 10px;font-weight:700}
header p{margin:0;max-width:66ch;color:#cfc7bc}
.figs{display:flex;flex-wrap:wrap;gap:12px 40px;margin-top:22px}.figs b{display:block;font-size:34px;line-height:1.1;font-variant-numeric:tabular-nums}.figs span{color:#cfc7bc;font-size:14px}
.reg{background:var(--acc);color:light-dark(#fff,#171513);padding:12px 0;font-weight:500}.reg.ok{background:var(--up)}
nav{display:flex;flex-wrap:wrap;gap:8px;padding:20px 0 4px}
button{font:inherit;font-size:15px;min-height:44px;padding:0 16px;border:1px solid var(--line);background:var(--panel);color:var(--ink);border-radius:4px;cursor:pointer}
button[aria-pressed=true]{background:var(--ink);color:var(--bg);border-color:var(--ink)}button:focus-visible,a:focus-visible{outline:3px solid var(--acc);outline-offset:2px}
h2{font-size:24px;line-height:1.2;margin:28px 0 4px}h2+p{margin:0 0 14px;color:var(--mut);max-width:70ch}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(min(100%,390px),1fr));gap:16px}
article{background:var(--panel);padding:16px;border-radius:4px;display:flex;flex-direction:column;gap:10px}
.top{display:flex;justify-content:space-between;gap:12px;align-items:baseline}.top h3{margin:0;font-size:24px;line-height:1.1}.top small{color:var(--mut);font-size:14px;display:block;font-weight:400;margin-top:3px}
.st{text-align:end;font-size:14px;color:var(--mut);white-space:nowrap}.st b{display:block;color:var(--ink);font-size:15px}
svg{display:block;width:100%;height:250px;touch-action:pan-y}
svg text{font:12px "Schibsted Grotesk",sans-serif;fill:var(--mut)}
dl{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px 12px;margin:0}dt{font-size:13px;color:var(--mut)}dd{margin:0;font-weight:500;font-variant-numeric:tabular-nums}
.nt{margin:0;padding:0;list-style:none;font-size:14px}.nt li{padding:4px 0;border-top:1px solid var(--line)}
a{color:inherit}.tip{font-size:13px;color:var(--mut);min-height:20px;font-variant-numeric:tabular-nums}
.ctx{margin:16px 0 0;padding:0;list-style:none;max-width:90ch}.ctx li{padding:3px 0}
.scroll{overflow-x:auto;background:var(--panel);border-radius:4px;padding:4px 16px}table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}
th,td{text-align:start;padding:9px 14px 9px 0;border-bottom:1px solid var(--line);white-space:nowrap}th{font-size:13px;font-weight:500;color:var(--mut)}tr:last-child td{border-bottom:0}
.key{display:flex;flex-wrap:wrap;gap:4px 18px;font-size:14px;color:var(--mut);margin:0 0 12px}.key i{display:inline-block;width:18px;height:3px;vertical-align:middle;margin-inline-end:6px}
footer{margin:36px 0 48px;color:var(--mut);font-size:15px;max-width:72ch}
@media(max-width:480px){dl{grid-template-columns:repeat(2,minmax(0,1fr))}}
</style></head><body>
<header><div class="in"><h1 id="ttl"></h1><p id="sub"></p><div class="figs" id="figs"></div></div></header>
<div id="reg" class="reg"><div class="in" id="regt"></div></div>
<main><ul class="ctx" id="ctx"></ul><nav id="nav" aria-label="形态筛选"></nav>
<p class="key" style="margin-top:12px"><span><i style="background:var(--m10)"></i>10 日线</span><span><i style="background:var(--m20)"></i>20 日线</span><span><i style="background:var(--m50)"></i>50 日线</span><span><i style="background:var(--acc)"></i>突破位 / 止损参考</span><span><i style="background:var(--line);height:10px"></i>平台区间</span></p>
<div id="out"></div>
<section id="perf" hidden><h2>名单后续表现</h2><p>从 2026-12-28 的名单起记录。按原文打法量：升破突破位（EP 是开盘 5 分钟高点）进，止损当日低点，收盘跌破 10 日线走。没算分批止盈、手续费和滑点。</p></section>
<footer><p id="exc" hidden></p><p id="nod" hidden></p>分数只用于同一形态内排序，不是胜率。页面只用日线：进场要看当天开盘区间高点，止损放当日低点，且不宽于 1×ADR。EP 的催化剂需要自己核实。</footer></main>
<script id="data" type="application/json">__DATA__</script>
<script>{
const D=JSON.parse(document.getElementById('data').textContent),$=i=>document.getElementById(i);
const el=(t,p={},...k)=>{const e=document.createElement(t);for(const[a,v]of Object.entries(p))a==='class'?e.className=v:a in e&&a!=='style'?e[a]=v:e.setAttribute(a,v);e.append(...k.filter(x=>x!=null));return e};
const pc=(x,d=0,s)=>x==null?'—':(s&&x>0?'+':'')+(x*100).toFixed(d)+'%',px=x=>x==null?'—':x>=1000?Math.round(x).toLocaleString('en-US'):x.toFixed(2);
const day=d=>{d=String(d);return d.slice(0,4)+'-'+d.slice(4,6)+'-'+d.slice(6)},big=x=>x==null?'—':x>=1e12?(x/1e12).toFixed(2)+' 万亿':x>=1e8?(x/1e8).toFixed(0)+' 亿':(x/1e6).toFixed(0)+' 百万';
const ST={triggered:'已突破',ready:'临近触发',building:'构筑中',new:'当天跳空',holding:'守住低点',running:'还在涨，等',cracked:'出现裂缝',watch:'观察'};
const SN={breakout:'突破',ep:'EP 跳空',parabolic_short:'抛物线做空',parabolic_long:'抛物线反弹'};
const G=[['bt','已突破',x=>x.setup==='breakout'&&x.status==='triggered','最近 3 个交易日内收盘站上突破位，且没有跌回去。'],
['br','临近触发',x=>x.setup==='breakout'&&x.status==='ready','平台合格，离突破位不到 1×ADR。这是第二天开盘前要设提醒的名单。'],
['ep','EP 跳空',x=>x.setup==='ep','跳空 10% 以上、成交量至少 3 倍日均，之后没有收盘跌破当天低点。'],
['ps','抛物线做空',x=>x.setup==='parabolic_short','短期涨幅极大且连涨 3 天以上。等走弱信号，不要抢跑。'],
['pl','抛物线反弹',x=>x.setup==='parabolic_long','抛物线见顶后几天内跌掉一半以上。'],
['bb','还在构筑',x=>x.setup==='breakout'&&x.status==='building','平台不够 2 周，或离突破位还远。先放观察。'],
['wl','我的跟踪',x=>x.setup==='track','你指定的股票，不管有没有进涨幅前 2%。虚线是近 42 天高点。']];
const A=[...D.picks,...(D.watch||[]).filter(x=>x.metrics)];
const lead=x=>Object.entries(x.leader).map(([d,v])=>({21:'1 个月',63:'3 个月',126:'6 个月'})[d]+'涨幅前 '+Math.max(v,.1).toFixed(1)+'%').join('、');
function stats(x){const m=x.metrics;
 if(x.setup==='track')return[['现价',px(m.close)],['当天',pc(m.chg1,1,1)],['近期高点',px(m.high)],['离高点',pc(m.dist,1)],['高点后',m.days+' 天'],['回调低点',px(m.low)],['离 10 日线',pc(m.close/m.sma10-1,1,1)],['离 20 日线',pc(m.close/m.sma20-1,1,1)]];
 if(x.setup==='breakout')return[['现价',px(m.close)],['突破位',px(m.pivot)],[x.status==='triggered'?'高出突破位':'离突破位',pc(Math.abs(m.pivot/m.close-1),1)],['ADR',pc(m.adr,1)],['之前涨幅',pc(m.move)],['平台',m.base_len+' 天'],['回调深度',pc(m.depth)],[x.status==='triggered'?'止损宽度':'近 10 天振幅',pc(x.status==='triggered'?m.stop_width:m.tight,1)]];
 if(x.setup==='ep')return[['跳空',pc(m.gap,1)],['量比',m.rvol.toFixed(1)+' 倍'],['跳空日',day(m.ep_date).slice(5)],['当天低点',px(m.stop)],['现价',px(m.close)],['之前 3 个月',pc(m.prior_3m,0,1)],['净利增速',pc(m.eps_growth,0,1)],['营收增速',pc(m.rev_growth,0,1)]];
 if(x.setup==='parabolic_short')return[['现价',px(m.close)],['15 日涨幅',pc(m.gain)],['连涨',m.streak+' 天'],['当日高点',px(m.stop)],['10 日线',px(m.sma10)],['到 10 日线',pc(m.target_10)],['到 20 日线',pc(m.target_20)],['市值',big(x.mktcap)]];
 return[['现价',px(m.close)],['从高点跌',pc(m.drop)],['见顶后',m.days_since_top+' 天'],['低点',px(m.low)],['已反弹',pc(m.bounce)],['见顶前涨幅',pc(m.gain)],['高点',px(m.top)],['市值',big(x.mktcap)]]}
const NS='http://www.w3.org/2000/svg',S=(t,a,p)=>{const e=document.createElementNS(NS,t);for(const k in a)e.setAttribute(k,a[k]);p.append(e);return e};
function draw(svg,x,tip){const W=svg.clientWidth,H=250;if(!W)return;svg.replaceChildren();svg.setAttribute('viewBox',`0 0 ${W} ${H}`);
 const all=x.bars,n=Math.min(all.length,W<420?90:120),off=all.length-n,B=all.slice(off),R=52,ph=190,vy=200,vh=32,w=(W-R)/n;
 const ma=k=>all.map((_,i)=>i<k-1?null:all.slice(i-k+1,i+1).reduce((s,b)=>s+b[4],0)/k).slice(off),M=[[ma(50),'--m50'],[ma(20),'--m20'],[ma(10),'--m10']];
 const m=x.metrics,lvl=x.setup==='track'?m.high:x.setup==='breakout'?m.pivot:x.setup==='parabolic_long'?m.low:m.stop;
 let lo=Math.min(...B.map(b=>b[3]),lvl),hi=Math.max(...B.map(b=>b[2]),lvl);const pad=(hi-lo)*.05;lo=Math.max(lo-pad,lo*.9);hi+=pad;const lg=hi/lo>2.5,f=lg?Math.log:v=>v;
 const y=v=>4+(f(hi)-f(v))/(f(hi)-f(lo))*(ph-4),X=i=>i*w+w/2,mv=Math.max(...B.map(b=>b[5]))||1;
 if(x.setup==='breakout'){const a=B.findIndex(b=>b[0]>=m.base_start);if(a>=0)S('rect',{x:a*w,y:y(m.base_top),width:(n-a)*w,height:y(m.base_low)-y(m.base_top),fill:'var(--base)'},svg)}
 for(let k=0;k<4;k++){const v=lg?Math.exp(Math.log(lo)+(Math.log(hi)-Math.log(lo))*(k+.5)/4):lo+(hi-lo)*(k+.5)/4;S('line',{x1:0,x2:W-R,y1:y(v),y2:y(v),stroke:'var(--line)','stroke-width':.5},svg);if(Math.abs(y(v)-y(lvl))>13)S('text',{x:W-R+6,y:y(v)+4},svg).textContent=px(v)}
 B.forEach((b,i)=>{const up=b[4]>=b[1],c=up?'var(--up)':'var(--dn)',bw=Math.max(1,w-1.4);S('line',{x1:X(i),x2:X(i),y1:y(b[2]),y2:y(b[3]),stroke:c,'stroke-width':1},svg);
  S('rect',{x:X(i)-bw/2,y:y(Math.max(b[1],b[4])),width:bw,height:Math.max(1,Math.abs(y(b[1])-y(b[4]))),fill:c},svg);const h=b[5]/mv*vh;S('rect',{x:X(i)-bw/2,y:vy+vh-h,width:bw,height:h,fill:c,opacity:.45},svg)});
 for(const[a,c]of M){const p=a.map((v,i)=>v==null||v<lo||v>hi?null:X(i).toFixed(1)+' '+y(v).toFixed(1));let d='',pen=0;for(const q of p){if(!q){pen=0;continue}d+=(pen?'L':'M')+q;pen=1}S('path',{d,fill:'none',stroke:`var(${c})`,'stroke-width':1.5},svg)}
 S('line',{x1:0,x2:W-R,y1:y(lvl),y2:y(lvl),stroke:'var(--acc)','stroke-width':1.5,'stroke-dasharray':'5 3'},svg);const t=S('text',{x:W-R+6,y:y(lvl)+4,style:'fill:var(--ink);font-weight:700'},svg);t.textContent=px(lvl);
 let pm='',lx=-99;B.forEach((b,i)=>{const k=String(b[0]).slice(4,6);if(k!==pm&&i>1&&X(i)-lx>38&&X(i)<W-R-24){S('text',{x:X(i),y:H-4},svg).textContent=+k+' 月';lx=X(i)}pm=k});
 const cur=S('line',{y1:0,y2:vy+vh,stroke:'var(--mut)','stroke-width':.8,visibility:'hidden'},svg),rest=lead(x)||' ';tip.textContent=rest;
 svg.onpointermove=e=>{const i=Math.max(0,Math.min(n-1,Math.floor((e.clientX-svg.getBoundingClientRect().left)/w))),b=B[i],p=i+off>0?all[i+off-1][4]:b[1];cur.setAttribute('x1',X(i));cur.setAttribute('x2',X(i));cur.setAttribute('visibility','visible');tip.textContent=`${day(b[0])}　开 ${px(b[1])} 高 ${px(b[2])} 低 ${px(b[3])} 收 ${px(b[4])}（${pc(b[4]/p-1,1,1)}）`};
 svg.onpointerleave=()=>{cur.setAttribute('visibility','hidden');tip.textContent=rest}}
const jobs=new Map(),ro=new ResizeObserver(es=>es.forEach(e=>jobs.get(e.target)?.()));
function card(x){const svg=document.createElementNS(NS,'svg');svg.setAttribute('role','img');svg.setAttribute('aria-label',x.code+' 日 K 线');const tip=el('div',{class:'tip'});jobs.set(svg,()=>draw(svg,x,tip));ro.observe(svg);
 const notes=[...x.notes.map(t=>el('li',{},t))];if(x.setup==='ep'){const li=el('li',{},'催化剂：'+(x.catalyst||''));if(x.news&&/^https:/.test(x.news.url))li.append(x.catalyst?'；':'',el('a',{href:x.news.url,target:'_blank',rel:'noopener'},x.news.title));else if(!x.catalyst)li.append('未查到');notes.unshift(li)}
 if(x.also.length)notes.push(el('li',{},'同时符合：'+x.also.map(s=>SN[s]).join('、')));if(x.rs!=null)notes.push(el('li',{},`QQQ 回撤 ${pc(-D.pullback.chg)} 的那段时间，它${x.rs<0?'跌 ':'涨 '}${pc(Math.abs(x.rs))}`));if(x.next_earnings)notes.push(el('li',{},'下次财报约 '+x.next_earnings+'（按去年同期推算）'));
 return el('article',{},el('div',{class:'top'},el('h3',{},x.code,el('small',{},[x.name,x.industry].filter(Boolean).join(' · '))),el('div',{class:'st'},...(x.setup==='track'?[el('b',{},x.label)]:[el('b',{},ST[x.status]),Math.round(x.score)+' 分']))),svg,tip,
 el('dl',{},...stats(x).map(([a,b])=>el('div',{},el('dt',{},a),el('dd',{},b)))),notes.length?el('ul',{class:'nt'},...notes):null)}
function show(k){try{localStorage.qs=k}catch{}for(const b of $('nav').children)b.setAttribute('aria-pressed',b.dataset.k===k);ro.disconnect();jobs.clear();
 $('out').replaceChildren(...G.filter(g=>k==='all'?g[0]!=='bb'&&(g[0]!=='wl'||cnt(g)):g[0]===k).flatMap(([id,t,f,d])=>{const xs=A.filter(f);return[el('h2',{},`${t}（${xs.length}）`),el('p',{},xs.length?d:d+' 今天没有符合条件的。'),el('div',{class:'grid'},...xs.map(card))]}))}
const cnt=g=>A.filter(g[2]).length,g=id=>cnt(G.find(a=>a[0]===id));
$('ttl').textContent=`${g('br')} 只临近突破，${g('bt')} 只刚突破`;
$('sub').textContent=`数据截止 ${day(D.data_day)}${D.live?'（盘中，当天日线未走完）':' 收盘'}。从 ${D.n_universe.toLocaleString('en-US')} 只美股里按 Qullamaggie 的三种形态筛出，${D.run_at} 运行。`;
if(D.excluded.length){$('exc').hidden=false;$('exc').textContent='形态符合但正在被收购，已剔除：'+D.excluded.map(x=>`${x.code.replace('US.','')}（${x.why}）`).join('；')+'。'}
if(D.no_data.length){$('nod').hidden=false;$('nod').textContent=`${D.no_data.length} 只初筛股票没有当天日线，没有检测：`+D.no_data.map(c=>c.replace('US.','')).join('、')+'。'}
$('figs').append(...[[g('br')+g('bt'),'突破'],[g('ep'),'EP 跳空'],[g('ps')+g('pl'),'抛物线'],[g('bb'),'还在构筑']].map(([a,b])=>el('div',{},el('b',{},String(a)),el('span',{},b))));
$('ctx').append(...(D.context||[]).map(t=>el('li',{},t+'。')));
if(D.perf){const T=D.perf.rows,row=(t,a)=>el('tr',{},...a.map(v=>el(t,{},v)));$('perf').hidden=false;$('perf').append(el('ul',{class:'ctx',style:'margin:0 0 14px'},...D.perf.lines.map(t=>el('li',{},t))));
 if(T.length)$('perf').append(el('div',{class:'scroll'},el('table',{},el('thead',{},row('th',['代码','形态','进场日','进场价','止损','现价 / 离场价','涨跌','R','状态'])),el('tbody',{},...T.map(t=>row('td',[t.code.slice(3),t.kind==='ep'?'盘前 EP':'突破',day(t.trade_day).slice(5),px(t.entry),px(t.stop),px(t.last),pc(t.pct,1,1),(t.r>0?'+':'')+t.r.toFixed(2),t.why||'还拿着']))))))}
$('reg').classList.toggle('ok',D.regime_state==='ok');$('regt').textContent=D.regime_text;
$('nav').append(...[['all','全部'],...G.filter(g=>g[0]!=='wl'||cnt(g))].map(a=>{const b=el('button',{type:'button'},a[0]==='all'?a[1]:`${a[1]} ${cnt(a)}`);b.dataset.k=a[0];b.onclick=()=>show(a[0]);return b}));
let k0='all';try{k0=localStorage.qs||k0}catch{}show(k0==='all'||G.some(a=>a[0]===k0)?k0:'all');
}</script></body></html>
"""


def render(js: dict) -> str:
    data = json.dumps(js, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace("\u2028", "").replace("\u2029", "")
    return _PAGE.replace("__DATA__", data)
