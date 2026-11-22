"""Offline PAPER ETF dual-momentum study."""
from __future__ import annotations
import argparse,csv,json,statistics
from decimal import Decimal
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from app.core.execution_guard import assert_paper_mode
from scripts.run_orb_ablation_study import digest,dump
from scripts.run_swing_research_study import Daily,indicator_series,performance
D=Decimal
ETFS=("NIFTYBEES","JUNIORBEES","MID150BEES","GOLDBEES")
def cost(side,q,p):
 t=p*q;b=max(D(5),min(D(20),t*D(".001")));f=b+t*D(".001")+t*D(".000030699")+t*D(".000001")+(t*D(".00015") if side=="BUY" else D(0))+t*D(".0005")+(b+t*D(".000030699")+t*D(".000001"))*D(".18")+(D("15.93") if side=="SELL" else D(0));return t,f
def load(folder):
 m=json.loads((folder/"etf_download_manifest.json").read_text())
 if any(m["symbols"].get(s,{}).get("status")!="CLEAN" for s in ETFS):raise ValueError("ETF validation failed closed")
 data={}
 for s in ETFS:
  with (folder/(s+"_1d.csv")).open() as f:data[s]=[Daily(r["date"],D(r["open"]),D(r["high"]),D(r["low"]),D(r["close"]),D(r["volume"])) for r in csv.DictReader(f)]
 days=sorted(set.intersection(*(set(x.day for x in b) for b in data.values())))
 return {s:[next(x for x in b if x.day==d) for d in days] for s,b in data.items()},days,m
def monthend(days,i):return i+1==len(days) or days[i+1][:7]!=days[i][:7]
def run(data,days,var,capital,yieldcash=False,bench=None):
 ind={s:indicator_series(b) for s,b in data.items()};all_days=[x.day for x in data["NIFTYBEES"]];indices=[all_days.index(d) for d in days];cash=capital;pos={};trades=[];orders=[];curve=[capital];cash_fractions=[]
 for step,i in enumerate(indices):
  sig=i-1;final=step==len(indices)-1
  ready=i>=252
  if yieldcash:cash+=cash*D(".06")/D(365)
  if bench:targets={"NIFTYBEES_BH":["NIFTYBEES"],"GOLDBEES_BH":["GOLDBEES"],"STATIC_60_40_BH":["NIFTYBEES","GOLDBEES"]}[bench]
  else:
   targets=[]
   if ready and monthend(all_days,sig):
    scores=[]
    for s in ETFS:
     c=data[s][sig].close
     if c>ind[s]["sma"][200][sig]:
      r=c/data[s][sig-126].close-1
      if var=="DM3_TOP2_COMPOSITE_VOL":
       rr=[float(data[s][j].close/data[s][j-1].close-1) for j in range(sig-62,sig+1)];v=statistics.stdev(rr);r=D(str((float(c/data[s][sig-63].close-1)+float(r)+float(c/data[s][sig-252].close-1))/3/v if v else -1))
      if r>0:scores.append((r,s))
    targets=[s for _,s in sorted(scores,reverse=True)[:(1 if var=="DM1_TOP1_6M" else 2)]]
  if final or (not bench and monthend(all_days,sig)):
   keep=set() if final else set(targets)
   for s in list(pos):
    if s not in keep:
     p=pos.pop(s);t,f=cost("SELL",p["q"],data[s][i].open);gross=t-p["raw"];net=t-f-p["basis"];cash+=t-f;trades.append({"symbol":s,"net_inr":net,"gross_inr":gross,"friction_inr":gross-net,"raw_entry_notional_inr":p["raw"],"gross_bps":gross/p["raw"]*10000,"friction_bps":(gross-net)/p["raw"]*10000});orders.append({"symbol":s,"side":"SELL","signal_date":all_days[sig],"fill_date":all_days[i],"full_exit":True})
  if ((bench and ready and not pos and not final) or (not bench and ready and monthend(all_days,sig) and not final)):
   nav=cash+sum(p["q"]*data[s][i].open for s,p in pos.items());weights={"NIFTYBEES":D(".6"),"GOLDBEES":D(".4")} if bench=="STATIC_60_40_BH" else {s:D(1)/len(targets) for s in targets}
   for s in targets:
    if s in pos:continue
    q=int(nav*weights[s]/data[s][i].open)
    while q:
     t,f=cost("BUY",q,data[s][i].open)
     if t+f<=cash:break
     q-=1
    if q:cash-=t+f;pos[s]={"q":q,"raw":t,"basis":t+f};orders.append({"symbol":s,"side":"BUY","signal_date":all_days[sig],"fill_date":all_days[i]})
  nav=cash+sum(p["q"]*data[s][i].close for s,p in pos.items());curve.append(nav);cash_fractions.append(cash/nav if nav else D(0))
 m=performance(trades,curve,days);n=sum((x["raw_entry_notional_inr"] for x in trades),D(0));m.update({"full_exits":len(trades),"partial_trims":0,"weighted_friction_bps":sum((x["friction_inr"] for x in trades),D(0))/n*10000 if n else D(0),"cash_yield_inr":curve[-1]-capital-sum((x["net_inr"] for x in trades),D(0)),"pct_time_in_cash":sum(cash_fractions,D(0))/len(cash_fractions)*100});return {"metrics":m,"orders":orders,"trades":trades,"curve":[str(x) for x in curve],"curve_dates":days}
def main(argv=None):
 p=argparse.ArgumentParser();p.add_argument("--data-dir",type=Path,default=ROOT/"data/historical_daily_etf");p.add_argument("--output-dir",type=Path,default=ROOT/"reports");a=p.parse_args(argv);assert_paper_mode();data,days,audit=load(a.data_dir);cut=int(len(days)*.6);train,hold=days[:cut],days[cut:];r={"audit":audit,"split":{"common_sessions":len(days),"train":train,"holdout":hold},"results":[]}
 for label,ds in (("train",train),("holdout",hold)):
  for b in ("NIFTYBEES_BH","GOLDBEES_BH","STATIC_60_40_BH"):r["results"].append({"variant":b,"capital":D(500000),"cash_mode":"0% cash","split":label,"result":run(data,ds,"",D(500000),bench=b)})
  for v in ("DM1_TOP1_6M","DM2_TOP2_6M_EW","DM3_TOP2_COMPOSITE_VOL"):
   for c in (D(50000),D(100000),D(500000)):
    for y in (False,True):r["results"].append({"variant":v,"capital":c,"cash_mode":"6% liquid proxy" if y else "0% cash","split":label,"result":run(data,ds,v,c,y)})
 b={x["variant"]:x["result"]["metrics"] for x in r["results"] if x["split"]=="holdout" and "_BH" in x["variant"]}
 for x in r["results"]:
  if x["split"]=="holdout" and x["variant"].startswith("DM"):
   m=x["result"]["metrics"];checks={"positive_net":m["net_inr"]>0,"pf":m["profit_factor"]>=D("1.25"),"dd":m["max_dd_pct"]<b["NIFTYBEES_BH"]["max_dd_pct"],"sharpe":m["sharpe"]>b["NIFTYBEES_BH"]["sharpe"]};x["gate"]={"status":"PASS" if all(checks.values()) else "FAIL","checks":checks}
 r["calendar_year_returns"]={}
 for x in r["results"]:
  if x["capital"]!=D(500000) or x["cash_mode"]!="0% cash" or x["variant"] not in ("NIFTYBEES_BH","GOLDBEES_BH","STATIC_60_40_BH","DM1_TOP1_6M","DM2_TOP2_6M_EW","DM3_TOP2_COMPOSITE_VOL"):continue
  years={}
  for year in ("2023","2024","2025","2026"):
   pairs=[(d,D(v)) for d,v in zip(x["result"]["curve_dates"],x["result"]["curve"]) if d.startswith(year)]
   if len(pairs)>1:years[year]=((pairs[-1][1]/pairs[0][1])-1)*100
  r["calendar_year_returns"][x["variant"]+"_"+x["split"]]=years
 r["verdict"]="PASS" if any(x.get("gate",{}).get("status")=="PASS" for x in r["results"]) else "FAIL";dump(a.output_dir/"phase4_etf_dual_momentum_freeze.json",{"inputs_sha256":{s:digest(a.data_dir/(s+"_1d.csv")) for s in ETFS},"common_sessions":len(days),"train_sessions":len(train),"holdout_sessions":len(hold),"ranges":[train[0],train[-1],hold[0],hold[-1]]});dump(a.output_dir/"phase4_etf_dual_momentum_report.json",r)
 lines=["# Phase 4 ETF Dual Momentum","","**"+r["verdict"]+"**","","|Variant|Capital|Cash|Split|Exits|Cash %|Return %|Friction bps|PF|Sharpe|DD %|Net INR|Gate|","|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---|"]
 for x in r["results"]:
  m=x["result"]["metrics"];lines.append(f"|{x['variant']}|{x['capital']}|{x['cash_mode']}|{x['split']}|{m['full_exits']}|{m['pct_time_in_cash']:.2f}|{m['total_return_pct']:.2f}|{m['weighted_friction_bps']:.2f}|{m['profit_factor']:.3f}|{m['sharpe']:.3f}|{m['max_dd_pct']:.2f}|{m['net_inr']:.2f}|{x.get('gate',{}).get('status','Benchmark/Train')}|")
 lines+=["","## Calendar-year returns (%)","", "| Series/split | 2023 | 2024 | 2025 | 2026 YTD |","|---|---:|---:|---:|---:|"]
 for key,years in r["calendar_year_returns"].items():lines.append(f"|{key}|{years.get('2023','')}|{years.get('2024','')}|{years.get('2025','')}|{years.get('2026','')}|")
 (a.output_dir/"phase4_etf_dual_momentum_report.md").write_text("\n".join(lines)+"\n")
if __name__=="__main__":main()
