"""Offline PAPER Phase 4.1 ETF risk-control study."""
from __future__ import annotations
import argparse,json,statistics
from decimal import Decimal
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from app.core.execution_guard import assert_paper_mode
from scripts.run_orb_ablation_study import digest,dump
from scripts.run_etf_dual_momentum_study import ETFS,cost,load,monthend
from scripts.run_swing_research_study import indicator_series,performance
D=Decimal
def weight(bars,i,base):
 rs=[float(bars[j].close/bars[j-1].close-1) for j in range(i-19,i+1)]
 vol=D(str(statistics.stdev(rs)*(252**.5)))
 return base*min(D(1),D(".12")/vol) if vol else base
def study(data,dates,name,capital,cashmode):
 all_days=[x.day for x in data["NIFTYBEES"]];idx=[all_days.index(d) for d in dates];ind={s:indicator_series(b) for s,b in data.items()};cash=capital;pos={};trades=[];orders=[];curve=[capital];cashfrac=[];peak=capital;peakday=dates[0];dd=D(0);trough=dates[0]
 for step,i in enumerate(idx):
  sig=i-1;final=step==len(idx)-1;ready=i>=252
  if cashmode:cash+=cash*D(".06")/D(365)
  targets=[];bases={}
  if ready and monthend(all_days,sig):
   scores=[]
   for s in ETFS:
    c=data[s][sig].close
    if c>ind[s]["sma"][200][sig]:
     r=c/data[s][sig-126].close-1
     if r>0:scores.append((r,s))
   count=2 if "DM2" in name else 1
   targets=[s for _,s in sorted(scores,reverse=True)[:count]]
   for s in targets:
    base=D(1)/count
    bases[s]=weight(data[s],sig,base) if "VOL" in name else base
  for s in list(pos):
   trailing="TRAIL" in name and data[s][sig].close<pos[s]["peak"]*D(".90")
   if final or trailing or (ready and monthend(all_days,sig) and s not in targets):
    p=pos.pop(s);t,f=cost("SELL",p["q"],data[s][i].open);gross=t-p["raw"];net=t-f-p["basis"];cash+=t-f;trades.append({"symbol":s,"net_inr":net,"gross_inr":gross,"friction_inr":gross-net,"raw_entry_notional_inr":p["raw"],"gross_bps":gross/p["raw"]*10000,"friction_bps":(gross-net)/p["raw"]*10000});orders.append({"symbol":s,"side":"SELL","signal_date":all_days[sig],"fill_date":all_days[i],"reason":"TRAIL" if trailing else "REBALANCE_OR_FINAL"})
   else:pos[s]["peak"]=max(pos[s]["peak"],data[s][sig].close)
  if ready and monthend(all_days,sig) and not final:
   nav=cash+sum(p["q"]*data[s][i].open for s,p in pos.items())
   for s in targets:
    if s in pos:continue
    q=int(nav*bases[s]/data[s][i].open)
    while q:
     t,f=cost("BUY",q,data[s][i].open)
     if t+f<=cash:break
     q-=1
    if q:cash-=t+f;pos[s]={"q":q,"raw":t,"basis":t+f,"peak":data[s][i].close};orders.append({"symbol":s,"side":"BUY","signal_date":all_days[sig],"fill_date":all_days[i],"weight":bases[s]})
  nav=cash+sum(p["q"]*data[s][i].close for s,p in pos.items());curve.append(nav);cashfrac.append(cash/nav if nav else D(0))
  if nav>peak:peak,peakday=nav,dates[step]
  draw=(peak-nav)/peak*100
  if draw>dd:dd,trough=draw,dates[step]
 m=performance(trades,curve,dates);notional=sum((x["raw_entry_notional_inr"] for x in trades),D(0));total=curve[-1]-capital;bygold=sum((x["net_inr"] for x in trades if x["symbol"]=="GOLDBEES"),D(0));m.update({"ending_equity_inr":curve[-1],"total_net_inr":total,"avg_trade_net_inr":sum((x["net_inr"] for x in trades),D(0))/len(trades) if trades else D(0),"weighted_friction_bps":sum((x["friction_inr"] for x in trades),D(0))/notional*10000 if notional else D(0),"pct_time_in_cash":sum(cashfrac,D(0))/len(cashfrac)*100,"gold_net_inr":bygold,"non_gold_net_inr":sum((x["net_inr"] for x in trades),D(0))-bygold,"peak_date":peakday,"trough_date":trough,"max_dd_pct":dd,"cash_yield_inr":total-sum((x["net_inr"] for x in trades),D(0))});return {"metrics":m,"orders":orders,"trades":trades,"curve":[str(x) for x in curve],"curve_dates":dates}
def main(argv=None):
 p=argparse.ArgumentParser();p.add_argument("--data-dir",type=Path,default=ROOT/"data/historical_daily_etf");p.add_argument("--output-dir",type=Path,default=ROOT/"reports");a=p.parse_args(argv);assert_paper_mode();freeze=json.loads((ROOT/"reports/phase4_etf_dual_momentum_freeze.json").read_text())
 if any(digest(a.data_dir/(s+"_1d.csv"))!=h for s,h in freeze["inputs_sha256"].items()):raise ValueError("frozen ETF hash mismatch")
 data,days,_=load(a.data_dir);train=[d for d in days if "2022-11-25"<=d<="2024-11-19"];hold=[d for d in days if "2024-11-21"<=d<="2026-11-20"];r={"hash_verified":True,"evaluation":{"train":train,"holdout":hold},"results":[]}
 for split,ds in (("train",train),("holdout",hold)):
  for v in ("DM1_TOP1_6M","DM2_TOP2_6M_EW","DM1_VOL_TARGET","DM1_TRAIL_STOP","DM2_VOL_TARGET","DM1_VOL_TRAIL"):
   for c in (D(50000),D(500000)):
    for y in (False,True):r["results"].append({"variant":v,"capital":c,"cash_mode":"6% liquid proxy" if y else "0% cash","split":split,"result":study(data,ds,v,c,y)})
 prior=json.loads((ROOT/"reports/phase4_etf_dual_momentum_report.json").read_text())
 bench={x["variant"]:x["result"]["metrics"] for x in prior["results"] if x["split"]=="holdout" and x["variant"] in ("NIFTYBEES_BH","STATIC_60_40_BH")}
 for x in r["results"]:
  if x["split"]=="holdout" and x["capital"]==D(500000):
   m=x["result"]["metrics"]
   for label,b in bench.items():
    x.setdefault("gates",{})[label]={"status":"PASS" if m["total_net_inr"]>0 and m["profit_factor"]>D("1.3") and m["sharpe"]>float(b["sharpe"]) and m["max_dd_pct"]<D(str(b["max_dd_pct"])) else "FAIL"}
 r["verdict"]="PASS" if any(g.get("status")=="PASS" for x in r["results"] for g in x.get("gates",{}).values()) else "FAIL";dump(a.output_dir/"phase4_1_etf_risk_control_report.json",r)
 lines=["# Phase 4.1 ETF Risk Control","","**FAIL**","","|Variant|Capital|Cash|Split|Return %|Total Net INR|Avg Trade INR|PF|Sharpe|DD %|Cash %|Gold/NonGold INR|","|---|---:|---|---|---:|---:|---:|---:|---:|---:|---:|---|"]
 for x in r["results"]:
  m=x["result"]["metrics"];lines.append(f"|{x['variant']}|{x['capital']}|{x['cash_mode']}|{x['split']}|{m['total_return_pct']:.2f}|{m['total_net_inr']:.2f}|{m['avg_trade_net_inr']:.2f}|{m['profit_factor']:.3f}|{m['sharpe']:.3f}|{m['max_dd_pct']:.2f}|{m['pct_time_in_cash']:.2f}|{m['gold_net_inr']:.2f}/{m['non_gold_net_inr']:.2f}|")
 (a.output_dir/"phase4_1_etf_risk_control_report.md").write_text("\n".join(lines)+"\n")
if __name__=="__main__":main()

