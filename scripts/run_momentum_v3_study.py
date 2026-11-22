"""Frozen-rule, offline PAPER NIFTY100 momentum study; never submits orders."""
from __future__ import annotations
import argparse, json, math, statistics
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1]; sys.path.insert(0,str(ROOT))
from app.core.execution_guard import assert_paper_mode
from scripts.download_daily_candles import read_daily
from scripts.run_orb_ablation_study import digest, dump
from scripts.run_swing_research_study import CNCCosts, Daily, indicator_series, performance
D=Decimal
VARIANTS={'V1':(10,20,False),'V2':(10,20,True),'V3':(5,15,True)}
CAPITALS={'V1':(D(100000),D(500000)),'V2':(D(100000),D(500000)),'V3':(D(100000),D(250000))}

def score(bars,i):
  """Prior-close 6m/12m score, each return divided by matching daily volatility."""
  if i<252:return None
  def leg(days):
    ret=bars[i-5].close/bars[i-5-days].close-1
    rs=[float(bars[j].close/bars[j-1].close-1) for j in range(i-5-days+1,i-4)]
    vol=statistics.stdev(rs) if len(rs)>1 else 0
    return float(ret)/vol if vol else None
  a,b=leg(126),leg(252)
  return None if a is None or b is None else (a+b)/2

def load(folder):
  m=json.loads((folder/'nifty100_download_manifest.json').read_text())
  clean=[s for s,v in m['symbols'].items() if v['status']=='CLEAN' and s!='NIFTY50' and s not in m['excluded']]
  if len(clean)!=72: raise ValueError('Manifest must contain exactly 72 clean, non-truncated equities')
  data={}
  for s in clean:
    rows=read_daily(folder/f'{s}_1d.csv'); data[s]=[Daily(r['date'],D(r['open']),D(r['high']),D(r['low']),D(r['close']),D(r['volume'])) for r in rows]
  # Explicit user-authorized validated regime/benchmark exception; no raw file is changed.
  rows=read_daily(ROOT/'data/historical_daily/NIFTY50_1d.csv'); data['NIFTY50']=[Daily(r['date'],D(r['open']),D(r['high']),D(r['low']),D(r['close']),D(r['volume'])) for r in rows]
  common=sorted(set.intersection(*(set(x.day for x in b) for b in data.values())))
  data={s:[next(x for x in b if x.day==d) for d in common] for s,b in data.items()}
  return data,common,m,clean

def precompute_rankings(data):
  """Compute every signal once; simulation consumes only prior-close information."""
  indicators={s:indicator_series(b) for s,b in data.items()}
  rankings=[]
  stats={}
  for symbol,bars in data.items():
    if symbol=='NIFTY50': continue
    returns=[0.0]+[float(bars[j].close/bars[j-1].close-1) for j in range(1,len(bars))]
    prefix=[0.0]; squares=[0.0]
    for value in returns: prefix.append(prefix[-1]+value); squares.append(squares[-1]+value*value)
    stats[symbol]=(returns,prefix,squares)
  def vol(symbol,start,end):
    _,prefix,squares=stats[symbol]; n=end-start
    mean=(prefix[end]-prefix[start])/n; variance=max(0.0,(squares[end]-squares[start])/n-mean*mean)
    return math.sqrt(variance)
  for i in range(len(next(iter(data.values())))):
    values=[]
    for symbol,bars in data.items():
      if symbol=='NIFTY50': continue
      value=None
      if i>=252:
        six=vol(symbol,i-5-126+1,i-4); twelve=vol(symbol,i-5-252+1,i-4)
        if six and twelve:
          value=.5*(float(bars[i-5].close/bars[i-5-126].close-1)/six)+.5*(float(bars[i-5].close/bars[i-5-252].close-1)/twelve)
      if value is not None and bars[i].close>indicators[symbol]['sma'][200][i]: values.append((value,symbol))
    rankings.append([s for _,s in sorted(values,reverse=True)])
  return indicators,rankings

def simulate(data,dates,name,capital,benchmark=None, prepared=None):
  if benchmark:
    symbols=[benchmark] if benchmark=='NIFTY50' else sorted(s for s in data if s!='NIFTY50'); top,buf,regime=len(symbols),999,False
  else: top,buf,regime=VARIANTS[name]; symbols=[]
  ind,ranking_cache=prepared if prepared else precompute_rankings(data)
  cash=capital; pos={}; trades=[]; orders=[]; curve=[capital]; costs=CNCCosts()
  indices=[next(i for i,x in enumerate(data['NIFTY50']) if x.day==day) for day in dates]
  for step,i in enumerate(indices):
    if i < 252:
      continue
    signal=i-1; nav=cash+sum(p['q']*data[s][i].open for s,p in pos.items())
    market=data['NIFTY50'][signal].close>ind['NIFTY50']['sma'][200][signal]
    final=step==len(indices)-1
    rebalance=(i-252)%21==0
    ranks=ranking_cache[signal]
    targets=symbols if benchmark else ranks[:top]
    for s in list(pos):
      rank=(ranks.index(s)+1 if s in ranks else 10**6)
      if final or data[s][signal].close<ind[s]['sma'][200][signal] or (rebalance and rank>buf):
        p=pos.pop(s); leg=costs.leg('SELL',p['q'],data[s][i].open); gross=data[s][i].open*p['q']-p['raw']; net=leg['turnover_inr']-leg['total_fees_inr']-p['basis']; friction=gross-net; cash+=leg['turnover_inr']-leg['total_fees_inr']; trades.append({'net_inr':net,'gross_inr':gross,'friction_inr':friction,'raw_entry_notional_inr':p['raw'],'gross_bps':gross/p['raw']*10000,'friction_bps':friction/p['raw']*10000,'full_exit':True}); orders.append({'side':'SELL','signal_date':data['NIFTY50'][signal].day,'fill_date':data['NIFTY50'][i].day,'full_exit':True})
    if rebalance and not final and (not regime or market):
      for s in targets:
        if s in pos or len(pos)>=top: continue
        q=int(nav/D(top)/data[s][i].open)
        while q and costs.leg('BUY',q,data[s][i].open)['turnover_inr']+costs.leg('BUY',q,data[s][i].open)['total_fees_inr']>cash:q-=1
        if q:
          leg=costs.leg('BUY',q,data[s][i].open); cash-=leg['turnover_inr']+leg['total_fees_inr']; pos[s]={'q':q,'raw':data[s][i].open*q,'basis':leg['turnover_inr']+leg['total_fees_inr']}; orders.append({'side':'BUY','signal_date':data['NIFTY50'][signal].day,'fill_date':data['NIFTY50'][i].day})
    curve.append(cash+sum(p['q']*data[s][i].close for s,p in pos.items()))
  m=performance(trades,curve,dates); notional=sum((x['raw_entry_notional_inr'] for x in trades),D(0)); m['weighted_friction_bps']=sum((x['friction_inr'] for x in trades),D(0))/notional*10000 if notional else D(0);m['partial_trims']=0;m['full_exits']=len(trades)
  return {'metrics':m,'orders':orders,'trades':trades}

def main(argv=None):
 p=argparse.ArgumentParser();p.add_argument('--data-dir',type=Path,default=ROOT/'data/historical_daily_nifty100');p.add_argument('--output-dir',type=Path,default=ROOT/'reports');a=p.parse_args(argv);assert_paper_mode();data,dates,manifest,clean=load(a.data_dir)
 train=[d for d in dates if d<='2024-11-22'];hold=[d for d in dates if d>='2024-11-25']
 if (len(train),len(hold),train[0],train[-1],hold[0],hold[-1])!=(740,495,'2021-11-30','2024-11-22','2024-11-25','2026-11-20'):raise ValueError('authorized observed 740/495 split unavailable')
 prior_nifty=ROOT/'data/historical_daily/NIFTY50_1d.csv'
 r={'universe':{'clean_files':77,'clean_equities':72,'quarantined':24,'truncated':4,'survivorship_bias':manifest['survivorship_bias'],'excluded':manifest['excluded'], 'nifty50_exception':{'path':str(prior_nifty),'sha256':digest(prior_nifty),'reason':'User-authorized previously validated regime/benchmark source. New manifest NIFTY50 was also CLEAN (1242 rows, no errors); no manifest index failure existed.'}},'split':{'common_sessions':len(dates),'train':train,'holdout':hold},'results':[],'rules':VARIANTS}
 prepared=precompute_rankings(data)
 for split,ds in [('train',train),('holdout',hold)]:
  for b in ('NIFTY50','EW'):
   x=simulate(data,ds,'V1',D(500000),benchmark=('NIFTY50' if b=='NIFTY50' else 'EW'),prepared=prepared);r['results'].append({'variant':b,'capital':500000,'split':split,'result':x})
  for v in VARIANTS:
   for c in CAPITALS[v]:r['results'].append({'variant':v,'capital':c,'split':split,'result':simulate(data,ds,v,c,prepared=prepared)})
 benchmarks={x['variant']:x['result']['metrics'] for x in r['results'] if x['split']=='holdout' and x['variant'] in ('NIFTY50','EW')}
 for row in r['results']:
  if row['split']!='holdout' or row['variant'] in ('NIFTY50','EW'): continue
  m=row['result']['metrics']; checks={'net_pf_1_35':m['profit_factor']>=D('1.35'),'net_expectancy_gt_2x_friction':m['net_inr']>2*m['friction_inr'],'dd_15':m['max_dd_pct']<=D(15),'higher_sharpe_both':m['sharpe']>benchmarks['NIFTY50']['sharpe'] and m['sharpe']>benchmarks['EW']['sharpe'],'lower_dd_both':m['max_dd_pct']<benchmarks['NIFTY50']['max_dd_pct'] and m['max_dd_pct']<benchmarks['EW']['max_dd_pct']};row['gate']={'status':'PASS' if all(checks.values()) else 'FAIL','checks':checks}
 r['verdict']='PASS' if any(x.get('gate',{}).get('status')=='PASS' for x in r['results']) else 'FAIL'; freeze={'created':datetime.now(timezone.utc).isoformat(),'rules':VARIANTS,'input_manifest_sha256':digest(a.data_dir/'nifty100_download_manifest.json'),'nifty50_exception':r['universe']['nifty50_exception'],'common_sessions':1235,'train_sessions':740,'holdout_sessions':495};dump(a.output_dir/'phase3_momentum_v3_freeze.json',freeze);dump(a.output_dir/'phase3_momentum_v3_report.json',r)
 lines=['# Phase 3 Momentum v3','','**'+r['verdict']+'**','', 'Universe: 72 clean non-truncated equities + separately validated NIFTY50; 24 validation quarantines and 4 truncated-history exclusions. Current constituents create survivorship bias; no point-in-time membership is claimed.', '', 'NIFTY50 exception: '+r['universe']['nifty50_exception']['reason'], '', '| Variant | Capital | Split | Exits | Partial | CAGR % | Return % | Win % | Gross bps | Weighted friction bps | Net expectancy INR | Net PF | Sharpe | Max DD % | Gate |','|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|']
 for row in r['results']:
  m=row['result']['metrics']; gate=row.get('gate',{}).get('status','Benchmark' if row['variant'] in ('NIFTY50','EW') else 'Train only');lines.append(f"| {row['variant']} | {row['capital']} | {row['split']} | {m['full_exits']} | {m['partial_trims']} | {m['cagr_pct']:.2f} | {m['total_return_pct']:.2f} | {m['win_pct']:.2f} | {m['gross_bps']:.2f} | {m['weighted_friction_bps']:.2f} | {m['net_inr']:.2f} | {m['profit_factor']:.3f} | {m['sharpe']:.3f} | {m['max_dd_pct']:.2f} | {gate} |")
 (a.output_dir/'phase3_momentum_v3_report.md').write_text('\n'.join(lines)+'\n',encoding='utf8')
if __name__=='__main__':main()
