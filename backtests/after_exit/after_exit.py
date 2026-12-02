"""B 账户每笔平仓之后：现价有没有先到目标位（相对于先破开仓现货止损），以及"一直拿到目标 / 止损 / 收盘"的期权收益（按 1 分钟 bid）。"""
import csv,glob,json,os,collections,statistics as st
D=os.environ.get("AFTER_EXIT_CACHE", "yhs_data/cache/after_exit")
rows=[]
for f in sorted(glob.glob("/home/user/yehangshe-vince/live/trades_????-??-??.csv")):
    d=os.path.basename(f)[7:17]
    if d<"2026-10-20": continue
    rows+=list(csv.DictReader(open(f,encoding="utf-8-sig")))
def stop_pct(day): return -22 if day>="2026-11-30" else (-25 if day>="2026-11-25" else -35)
out=[]
for r in rows:
    core=r["contract_symbol"].replace("O:",""); day=r["entry_time"][:10]
    fq,fg=f"{D}/q_{core}_{day}.json",f"{D}/g_{core}_{day}.json"
    if not (os.path.exists(fq) and os.path.exists(fg)): continue
    bid={q["quoted_at"][11:16]:q["bid_usd"] for q in json.load(open(fq))["quotes"] if q["bid_usd"]}
    spot={g["snapshot_at"][11:16]:g["underlying_price_usd"] for g in json.load(open(fg))["rows"] if g.get("underlying_price_usd")}
    sgn=-1 if r["action"]=="BUY_PUT" else 1
    tgt,stp=float(r["bl_target"]),float(r["bl_stop_spot"]); E=float(r["entry_option_price"])
    xt=r["exit_time"][11:16]; end="15:50" if r["contract_symbol"][-15:-9]==day[2:].replace("-","") else "15:59"
    mins=sorted(m for m in spot if xt<m<=end)
    def scan(stop_at50):
        maxb=0
        for m in mins:
            S=spot[m]; b=bid.get(m)
            if b: maxb=max(maxb,b)
            if sgn*(S-tgt)>=0: return "到目标",m,maxb
            if stop_at50 and b and (b/E-1)*100>=50: return "到+50%",m,maxb
            if sgn*(S-stp)<=0: return "先破止损",m,maxb
            if b and (b/E-1)*100<=stop_pct(day): return "期权止损",m,maxb
        return "收盘都没到",(mins[-1] if mins else xt),maxb
    ev,evt,maxb=scan(True)            # 分类：先到【目标或 +50%】还是先止损
    hev,hevt,_=scan(False)            # 模拟"不锁利一直拿"：到目标 / 止损 / 收盘才走（不看 +50%，避免事后挑最高点）
    hb=bid.get(hevt) or next((bid[m] for m in sorted(bid,reverse=True) if m<=hevt),None)
    out.append(dict(day=day,tk=r["ticker"],st=r["bl_structure"][:5],why=r["exit_reason"],roi=float(r["realized_roi_pct"]),
                    peak=float(r["peak_roi_pct"]),ev=ev,evt=evt,xt=xt,hold=(hb/E-1)*100 if hb else None,
                    maxafter=(maxb/E-1)*100 if maxb else None))
json.dump(out,open(D+"/../after_exit.json","w"),ensure_ascii=False)
print("覆盖",len(out),"/",len(rows))
U=6.5
def line(g,lab):
    if not g: return
    c=collections.Counter(x["ev"] for x in g)
    hold=[x["hold"] for x in g if x["hold"] is not None]
    good=c['到目标']+c['到+50%']
    print(f"{lab}: {len(g)} 笔 | 平仓后先到【目标或 +50%】{good}（{100*good/len(g):.0f}%：目标 {c['到目标']}、+50% {c['到+50%']}） / 先破现货止损 {c['先破止损']} / 期权止损 {c['期权止损']} / 收盘都没到 {c['收盘都没到']}"
          f" | 实际平均 {st.mean(x['roi'] for x in g):+.1f}%（合计 ${sum(x['roi'] for x in g)*U:+,.0f}）"
          f" | 若一直拿到目标/止损/收盘 平均 {st.mean(hold):+.1f}%（合计 ${sum(hold)*U:+,.0f}）")
for why in ["TRAILING_STOP","RATCHET_SOFT_STOP","SPOT_PROFIT_STOP","BREAKEVEN_STOP"]:
    line([x for x in out if x["why"]==why],why)
lock=[x for x in out if x["why"] in ("TRAILING_STOP","RATCHET_SOFT_STOP","SPOT_PROFIT_STOP","BREAKEVEN_STOP")]
line(lock,"锁利类合计")
for s in ["CLIFF","SPRIN","SHORT"]: line([x for x in lock if x["st"]==s],"  锁利·"+s)
for a,b,lab in [("2026-10-20","2026-11-09","10/20–11/09"),("2026-11-10","2099","11/10 起")]: line([x for x in lock if a<=x["day"]<=b],"  锁利·"+lab)
for lo,hi in [(0,20),(20,40),(40,80),(80,999)]: line([x for x in lock if lo<=x["peak"]<hi],f"  锁利·峰值 {lo}–{hi}%")
fast=[x for x in lock if (int(x["xt"][:2])*60+int(x["xt"][3:]))-0<9999]
print("\n到目标的锁利单（平仓→到目标）：")
for x in sorted(lock,key=lambda x:x["day"]):
    if x["ev"] in ("到目标","到+50%"): print(f"  {x['day']} {x['tk']} {x['st']} {x['why'][:10]} 实际 {x['roi']:+.0f}% 峰值 {x['peak']:+.0f}% {x['xt']}→{x['evt']} {x['ev']} 拿到那时 {x['hold']:+.0f}%")
