import json
from scripts.run_etf_dual_momentum_study import ROOT, cost, load
from decimal import Decimal

def report():
 return json.loads((ROOT/"reports/phase4_etf_dual_momentum_report.json").read_text())

def test_true_buy_hold_exit_counts():
 for split in ("train","holdout"):
  rows=report()["results"]
  assert next(x for x in rows if x["variant"]=="NIFTYBEES_BH" and x["split"]==split)["result"]["metrics"]["full_exits"]==1
  assert next(x for x in rows if x["variant"]=="GOLDBEES_BH" and x["split"]==split)["result"]["metrics"]["full_exits"]==1
  assert next(x for x in rows if x["variant"]=="STATIC_60_40_BH" and x["split"]==split)["result"]["metrics"]["full_exits"]==2

def test_holdout_benchmarks_enter_immediately_with_prior_context():
 rows=report()["results"]
 for name,exits in (("NIFTYBEES_BH",1),("GOLDBEES_BH",1),("STATIC_60_40_BH",2)):
  row=next(x for x in rows if x["variant"]==name and x["split"]=="holdout")
  assert row["result"]["orders"][0]["fill_date"]<="2024-11-25"
  assert row["result"]["metrics"]["full_exits"]==exits

def test_decimal_friction_and_next_open():
 turnover,fees=cost("SELL",1,Decimal("100"))
 assert isinstance(turnover,Decimal) and isinstance(fees,Decimal)
 for row in report()["results"]:
  for order in row["result"]["orders"]:assert order["fill_date"]>order["signal_date"]
  for trade in row["result"]["trades"]:assert trade["symbol"]

def test_manifest_validation_fail_closed():
 _,days,manifest=load(ROOT/"data/historical_daily_etf")
 assert len(days)==1242 and all(manifest["symbols"][s]["status"]=="CLEAN" for s in ("NIFTYBEES","JUNIORBEES","MID150BEES","GOLDBEES"))
