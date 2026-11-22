"""Read-only PAPER acquisition of raw NSE ETF daily candles."""
import argparse,csv,json,os
from datetime import date
from pathlib import Path
import sys
ROOT=Path(__file__).resolve().parents[1];sys.path.insert(0,str(ROOT))
import httpx
from app.core.clock import to_ist
from app.core.config import _load_env_file
from app.core.execution_guard import assert_paper_mode
from scripts.download_daily_candles import DailyAngelAdapter,read_only_request,validate_daily,windows
from scripts.run_orb_ablation_study import digest,dump
ETF=('NIFTYBEES','JUNIORBEES','MID150BEES','GOLDBEES')
MASTER='https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json'

def main(argv=None):
 p=argparse.ArgumentParser();p.add_argument('--start-date',type=date.fromisoformat,default=date(2021,11,21));p.add_argument('--end-date',type=date.fromisoformat,default=date(2026,11,20));p.add_argument('--output-dir',type=Path,default=ROOT/'data/historical_daily_etf');a=p.parse_args(argv);_load_env_file();assert_paper_mode()
 needed=('ANGEL_API_KEY','ANGEL_CLIENT_CODE','ANGEL_PASSWORD','ANGEL_TOTP_SECRET');missing=[x for x in needed if not os.environ.get(x)]
 if missing:print('MISSING_CREDENTIALS: '+', '.join(missing));return 2
 master=httpx.get(MASTER,timeout=60).json();tokens={x:str(next(r['token'] for r in master if r.get('exch_seg')=='NSE' and r.get('symbol')==x+'-EQ')) for x in ETF};a.output_dir.mkdir(parents=True,exist_ok=True);manifest={'requested_start':str(a.start_date),'requested_end':str(a.end_date),'symbols':{},'raw_unedited':True}
 provider=DailyAngelAdapter();provider._client.close();provider._client=httpx.Client(timeout=30,event_hooks={'request':[read_only_request]})
 try:
  for symbol,token in tokens.items():
   rows=[];errors=[]
   for start,end in windows(a.start_date,a.end_date,2000):
    try:
     for bar in provider.fetch_daily(symbol,token,start,end):rows.append({'symbol':symbol,'date':to_ist(bar.timestamp_utc).date().isoformat(),'timestamp_utc':bar.timestamp_utc.isoformat(),'open':str(bar.open),'high':str(bar.high),'low':str(bar.low),'close':str(bar.close),'volume':str(bar.volume)})
    except Exception as exc:errors.append({'type':type(exc).__name__,'start':str(start),'end':str(end)})
   path=a.output_dir/(symbol+'_1d.csv')
   with path.open('w',newline='',encoding='utf8') as f:
    w=csv.DictWriter(f,fieldnames=['symbol','date','timestamp_utc','open','high','low','close','volume']);w.writeheader();w.writerows(rows)
   audit=validate_daily(rows);audit.update({'token':token,'sha256':digest(path),'download_errors':errors});manifest['symbols'][symbol]=audit;dump(a.output_dir/'etf_download_manifest.json',manifest);print(symbol,audit['rows'],audit['status'],flush=True)
 finally:provider.close()
 manifest['status']='COMPLETE';dump(a.output_dir/'etf_download_manifest.json',manifest);return 1 if any(v['status']!='CLEAN' or v['download_errors'] for v in manifest['symbols'].values()) else 0
if __name__=='__main__':raise SystemExit(main())
