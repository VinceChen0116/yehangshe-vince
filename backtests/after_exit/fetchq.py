import csv,glob,json,os,sys
sys.path.insert(0,"/home/user/yehangshe-vince")
from config import SystemConfig
from yhs_client import YHSClient
D=os.environ.get("AFTER_EXIT_CACHE", "yhs_data/cache/after_exit")
c=YHSClient(SystemConfig.load(None))
rows=[]
for f in sorted(glob.glob("live/trades_????-??-??.csv")):
    if f[12:22]<"2026-10-20": continue
    rows+=list(csv.DictReader(open(f,encoding="utf-8-sig")))
seen=set(); n=0
for r in rows:
    core=r["contract_symbol"].replace("O:",""); day=r["entry_time"][:10]
    for kind,path,params in [("q",f"/v1/options/contract-quote-history/{core}",{"from":day,"to":day}),
                             ("g",f"/v1/options/contract-greeks-series/{core}",{"from":day,"to":day,"interval":"1m"})]:
        fp=f"{D}/{kind}_{core}_{day}.json"
        if os.path.exists(fp) or (kind,core,day) in seen: continue
        seen.add((kind,core,day))
        try:
            p=c.get(path,params); json.dump(p.get("data"),open(fp,"w")); n+=1
        except Exception as e:
            print("ERR",kind,core,day,str(e)[:120])
print("fetched",n,"remaining",c.quota_remaining)
