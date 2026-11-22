"""Offline PAPER Momentum v3.1: benchmark repair and predeclared risk controls."""
from __future__ import annotations
import argparse, json
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
from app.core.execution_guard import assert_paper_mode
from scripts.run_orb_ablation_study import digest,dump
from scripts.run_swing_research_study import CNCCosts,performance
from scripts.run_momentum_v3_study import load,precompute_rankings
D=Decimal
VARIANTS=('V2_BASE','V4_SMA50_STOP','V5_ATR3_TRAIL','V6_SMA50_CASH_YIELD')

def audit(manifest):
  quarantined={s:v for s,v in manifest['symbols'].items() if s in manifest['excluded'] and s not in ('ENRIN','JIOFIN','TATACAP','TMCV')}
  return {'quarantined':{s:{'reason':('NO_DATA_FROM_PROVIDER' if any(e.get('issue')=='NO_DATA' for e in v['errors']) else 'INVALID_OHLC'), 'errors':v['errors'],'anomalies':v['anomalies']} for s,v in quarantined.items()},'truncated':['ENRIN','JIOFIN','TATACAP','TMCV']}

def simulate(data,dates,variant,capital,prepared,benchmark=None):
  ind,ranks=prepared; all_dates=[x.day for x in data['NIFTY50']]; indices=[all_dates.index(d) for d in dates]
  costs=CNCCosts(); cash=capital;pos={};trades=[];orders=[];curve=[capital]
  symbols=['NIFTY50'] if benchmark=='NIFTY50_BH' else sorted(s for s in data if s!='NIFTY50') if benchmark=='EW72_BH' else []
  slots=len(symbols) if benchmark else 10
  for step,i in enumerate(indices):
    if i<252:continue
    signal=i-1;final=step==len(indices)-1;nav=cash+sum(p['q']*data[s][i].open for s,p in pos.items())
    if variant=='V6_SMA50_CASH_YIELD':cash+=cash*D('0.06')/D(365)
    regime=data['NIFTY50'][signal].close>ind['NIFTY50']['sma'][200][signal]
    for s in list(pos):
      p=pos[s];close=data[s][signal].close; exit_now=final
      if not benchmark:
        rank=(ranks[signal].index(s)+1 if s in ranks[signal] else 10**6)
        exit_now|=rank>20 or close<ind[s]['sma'][200][signal]
        if variant in ('V4_SMA50_STOP','V6_SMA50_CASH_YIELD'):exit_now|=close<ind[s]['sma'][50][signal]
        if variant=='V5_ATR3_TRAIL':exit_now|=close<p['peak']-D(3)*ind[s]['atr'][signal]
      if exit_now:
        leg=costs.leg('SELL',p['q'],data[s][i].open);gross=data[s][i].open*p['q']-p['raw'];net=leg['turnover_inr']-leg['total_fees_inr']-p['basis'];friction=gross-net;cash+=leg['turnover_inr']-leg['total_fees_inr'];trades.append({'net_inr':net,'gross_inr':gross,'friction_inr':friction,'raw_entry_notional_inr':p['raw'],'gross_bps':gross/p['raw']*10000,'friction_bps':friction/p['raw']*10000,'full_exit':True});orders.append({'side':'SELL','signal_date':all_dates[signal],'fill_date':all_dates[i],'full_exit':True});del pos[s]
      else:p['peak']=max(p['peak'],close)
    rebalance=(i-252)%21==0
    targets=symbols if benchmark else ranks[signal][:slots]
    if rebalance and not final and (benchmark or regime):
      for s in targets:
        if s in pos or len(pos)>=slots:continue
        q=int(nav/D(slots)/data[s][i].open)
        while q:
          leg=costs.leg('BUY',q,data[s][i].open)
          if leg['turnover_inr']+leg['total_fees_inr']<=cash:break
          q-=1
        if q:
          cash-=leg['turnover_inr']+leg['total_fees_inr'];pos[s]={'q':q,'raw':data[s][i].open*q,'basis':leg['turnover_inr']+leg['total_fees_inr'],'peak':data[s][i].close};orders.append({'side':'BUY','signal_date':all_dates[signal],'fill_date':all_dates[i]})
    curve.append(cash+sum(p['q']*data[s][i].close for s,p in pos.items()))
  m=performance(trades,curve,dates);notional=sum((x['raw_entry_notional_inr'] for x in trades),D(0));m.update({'full_exits':len(trades),'partial_trims':0,'weighted_friction_bps':sum((x['friction_inr'] for x in trades),D(0))/notional*10000 if notional else D(0)})
  return {'metrics':m,'trades':trades,'orders':orders}

def main(argv=None):
 p=argparse.ArgumentParser();p.add_argument('--data-dir',type=Path,default=ROOT/'data/historical_daily_nifty100');p.add_argument('--output-dir',type=Path,default=ROOT/'reports');a=p.parse_args(argv);assert_paper_mode();data,dates,manifest,_=load(a.data_dir);train=[d for d in dates if d<='2024-11-22'];hold=[d for d in dates if d>='2024-11-25'];
 if len(dates)!=1235 or len(train)!=740 or len(hold)!=495:raise ValueError('authorized freeze mismatch')
 prepared=precompute_rankings(data); report={'audit':audit(manifest),'split':{'common_sessions':1235,'train':train,'holdout':hold},'results':[],'cash_yield':'V6 only: 6.0% annualized Decimal idle-cash assumption; not ETF data.'}
 for split,ds in [('train',train),('holdout',hold)]:
  for bench in ('NIFTY50_BH','EW72_BH'):report['results'].append({'variant':bench,'capital':D(500000),'split':split,'result':simulate(data,ds,'V2_BASE',D(500000),prepared,bench)})
  for v in VARIANTS:
   for cap in (D(100000),D(500000)):report['results'].append({'variant':v,'capital':cap,'split':split,'result':simulate(data,ds,v,cap,prepared)})
 benchmarks={x['variant']:x['result']['metrics'] for x in report['results'] if x['split']=='holdout' and '_BH' in x['variant']}
 for x in report['results']:
  if x['split']=='holdout' and x['variant'] in VARIANTS:
   m=x['result']['metrics'];checks={'positive_net':m['net_inr']>0,'pf':m['profit_factor']>=D('1.35'),'dd':m['max_dd_pct']<=15,'sharpe':m['sharpe']>benchmarks['NIFTY50_BH']['sharpe'] and m['sharpe']>benchmarks['EW72_BH']['sharpe'],'lower_dd':m['max_dd_pct']<benchmarks['NIFTY50_BH']['max_dd_pct'] and m['max_dd_pct']<benchmarks['EW72_BH']['max_dd_pct']};x['gate']={'status':'PASS' if all(checks.values()) else 'FAIL','checks':checks}
 report['verdict']='PASS' if any(x.get('gate',{}).get('status')=='PASS' for x in report['results']) else 'FAIL';freeze={'created':datetime.now(timezone.utc).isoformat(),'common_sessions':1235,'nifty50_sha256':'b77d0a0c71e05f9a6b1482085c374ccd94d627a7fbf0d9d6ad47c439b7d03b9a','manifest_sha256':digest(a.data_dir/'nifty100_download_manifest.json'),'rules':VARIANTS};dump(a.output_dir/'phase3_momentum_v3_1_freeze.json',freeze);dump(a.output_dir/'phase3_momentum_v3_1_report.json',report);dump(a.output_dir/'nifty100_quarantine_audit.json',report['audit'])
 lines=['# Momentum v3.1','','**'+report['verdict']+'**','','| Variant | Capital | Split | Exits | Partial | Return % | Gross bps | Friction bps | Net PF | Sharpe | Max DD % | Net INR | Gate |','|---|---:|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|']
 for x in report['results']:
  m=x['result']['metrics'];lines.append(f"| {x['variant']} | {x['capital']} | {x['split']} | {m['full_exits']} | 0 | {m['total_return_pct']:.2f} | {m['gross_bps']:.2f} | {m['weighted_friction_bps']:.2f} | {m['profit_factor']:.3f} | {m['sharpe']:.3f} | {m['max_dd_pct']:.2f} | {m['net_inr']:.2f} | {x.get('gate',{}).get('status','Benchmark/Train')} |")
 (a.output_dir/'phase3_momentum_v3_1_report.md').write_text('\n'.join(lines)+'\n');(a.output_dir/'nifty100_quarantine_audit.md').write_text('# NIFTY100 quarantine audit\n\n'+json.dumps(report['audit'],indent=2)+'\n')
if __name__=='__main__':main()
