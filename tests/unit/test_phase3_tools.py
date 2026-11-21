"""Read-only operational tooling, durable reservations, and honest OOS gates."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path

import httpx
import pytest
import yaml

from app.core.clock import NSECalendar, ist_datetime
from app.core.config import get_order_journal_path
from app.execution.order_journal import OrderDispatchJournal
from scripts import burnin_healthcheck as burnin
from scripts import run_phase3_validation as validation
from scripts.verify_instruments import verify, main as verify_main

ROOT = Path(__file__).resolve().parents[2]


def test_default_journal_path_and_compose_volume_persist_reservations(monkeypatch, tmp_path):
  monkeypatch.delenv("ALPHATRADE_ORDER_JOURNAL_PATH", raising=False)
  monkeypatch.chdir(tmp_path)
  assert Path(get_order_journal_path()) == ROOT / "data/order_dispatch.sqlite3"
  service = yaml.safe_load((ROOT / "docker-compose.yml").read_text())["services"]["alphatrade-ai"]
  environment = dict(item.split("=", 1) for item in service["environment"])
  journal_path = Path(environment["ALPHATRADE_ORDER_JOURNAL_PATH"])
  assert journal_path.as_posix() == "/app/data/order_dispatch.sqlite3"
  assert "./data:/app/data" in service["volumes"]
  # Model the same host bind mount across two independent journal instances.
  local = tmp_path / "data" / journal_path.name
  first = OrderDispatchJournal(str(local))
  assert first.reserve("account", "key", "fingerprint", "tag") == (True, None)
  first.close()
  second = OrderDispatchJournal(str(local))
  assert second.reserve("account", "key", "fingerprint", "tag") == (False, None)
  with pytest.raises(ValueError):
    second.reserve("account", "key", "different", "tag")
  second.close()


def test_journal_migration_and_unknown_stuck_counters(tmp_path):
  import sqlite3
  path = tmp_path / "old.sqlite3"
  with sqlite3.connect(path) as conn:
    conn.execute("CREATE TABLE dispatches(account TEXT,key TEXT,fingerprint TEXT,tag TEXT,response TEXT,PRIMARY KEY(account,key))")
    conn.execute("INSERT INTO dispatches VALUES(?,?,?,?,?)", ("a", "legacy", "f", "t", None))
  journal = OrderDispatchJournal(str(path))
  journal.reserve("a", "fresh", "f", "t2")
  journal.conn.execute("INSERT INTO dispatches(account,key,fingerprint,tag,response) VALUES(?,?,?,?,?)", ("a", "ambiguous", "f", "t3", json.dumps({"status":"UNKNOWN"})))
  journal.conn.commit()
  result = journal.diagnostics()
  assert result == {"unknown":1,"pending":2,"stuck":1,"total":3}
  journal.close()


@pytest.fixture
def master_pair():
  return ({"ALIAS": {"tradingsymbol":"TMPV-EQ","token":"3456","exchange":"NSE","lotsize":1}},
          [{"symbol":"TMPV-EQ","token":"3456","exch_seg":"NSE","lotsize":"1"}])


def test_instrument_verifier_honors_explicit_alias(master_pair):
  assert verify(*master_pair) == []


@pytest.mark.parametrize("field,value", [("token","stale"),("exchange","NFO"),("tradingsymbol","OLD-EQ"),("lotsize",2),("lotsize",0)])
def test_instrument_verifier_rejects_stale_or_invalid_metadata(master_pair, field, value):
  config, master = master_pair
  config["ALIAS"][field] = value
  assert verify(config, master)


def test_nfo_lot_and_token_validation():
  config = {"NIFTY_OPT":{"tradingsymbol":"NIFTYCE","token":"123","exchange":"NFO","lotsize":65}}
  master = [{"symbol":"NIFTYCE","token":"123","exch_seg":"NFO","lotsize":"65"}]
  assert verify(config, master) == []
  master[0]["lotsize"] = "75"
  assert verify(config, master)[0]["field"] == "lotsize"


def test_verifier_cli_is_offline_by_default(tmp_path, master_pair, monkeypatch):
  config, master = master_pair
  config_path, snapshot = tmp_path / "config.json", tmp_path / "snapshot.json"
  config_path.write_text(json.dumps(config))
  snapshot.write_text(json.dumps(master))
  monkeypatch.setattr(httpx, "get", lambda *a, **k: pytest.fail("Unexpected network request"))
  assert verify_main(["--config",str(config_path),"--snapshot",str(snapshot)]) == 0
  master[0]["token"] = "new-token"
  snapshot.write_text(json.dumps(master))
  assert verify_main(["--config",str(config_path),"--snapshot",str(snapshot)]) == 1


@pytest.mark.parametrize("trades,expectancy,drawdown,historical,expected", [
  (100,"1","4.99",True,"PASS"), (99,"1","1",True,"FAIL"),
  (100,"0","1",True,"FAIL"), (100,"-1","1",True,"FAIL"),
  (100,"1","5.01",True,"FAIL"), (100,"1","1",False,"FAIL"),
  (100,"NaN","1",True,"FAIL"), (100,"1","NaN",True,"FAIL"),
])
def test_oos_gate(trades, expectancy, drawdown, historical, expected):
  assert validation.validation_gate(trades, Decimal(expectancy), Decimal(drawdown), Decimal("5"), historical)["status"] == expected


def test_missing_csv_produces_failed_report_not_fabricated_evidence(tmp_path):
  assert validation.main(["--data-dir",str(tmp_path / "missing"),"--output-dir",str(tmp_path)]) == 2
  report = json.loads((tmp_path / "phase3_oos_summary.json").read_text())
  assert report["status"] == "PENDING_DATA" and report["results"] == []
  assert "PENDING_DATA" in report["error"]


def test_walk_forward_windows_are_whole_disjoint_sessions():
  from app.data.models import CandleBar
  from app.research.walk_forward import session_walk_forward_folds
  bars = [CandleBar(symbol="TATASTEEL",timestamp_utc=ist_datetime(2026,11,day,9,minute),
                   open=Decimal("100"),high=Decimal("101"),low=Decimal("99"),close=Decimal("100"),volume=100)
          for day in range(10,15) for minute in (15,16)]
  folds = list(session_walk_forward_folds(bars,2,2))
  assert [len(testing) for _,testing in folds] == [4,2]
  assert all(training[-1].timestamp_utc < testing[0].timestamp_utc for training,testing in folds)
  assert not {bar.timestamp_utc for bar in folds[0][1]} & {bar.timestamp_utc for bar in folds[1][1]}


def test_actual_backtest_adapter_uses_frozen_profile_and_training_volume():
  from app.services.daily_runner import generate_realistic_session_bars
  bars = generate_realistic_session_bars("TATASTEEL",2026,11,10,Decimal("150"))
  bars += generate_realistic_session_bars("TATASTEEL",2026,11,11,Decimal("150"))
  result = validation.evaluate_symbol("TATASTEEL",bars,"NANO_5K",1,1,Decimal("1"))
  assert result["gate"]["status"] == "FAIL"  # Two fixture sessions cannot prove 100 OOS trades.
  assert result["drawdown_limit_pct"] == "5.00"
  assert len(result["folds"]) == 1
  assert result["slippage_multiplier"] == "1"


def mock_telemetry():
  watchdog = {"is_healthy":True,"active_window":True,"seconds_since_last_tick":10}
  return {"/health":{"status":"OK","execution_mode":"PAPER","watchdog":watchdog},
          "/runner/status":{"is_running":True,"poller_enabled":True,"jobs_count":9,"watchdog":dict(watchdog)},
          "/system/burnin/status":{"execution_mode":"PAPER","ledger_reconciled":True,"open_positions_count":0,
                                  "journal":{"unknown":0,"stuck":0},"kill_switch_active":False},
          "/execution/reconciliation/status":{"status":"HEALTHY","discrepancies_count":0,"margin_discrepancy_inr":"0"}}


@pytest.mark.parametrize("failure", [None,"unknown","stuck","stale","ledger","shadow","positions","scheduler","live"])
def test_burnin_checks_only_authenticated_gets(failure):
  data = mock_telemetry()
  state = data["/system/burnin/status"]
  if failure in ("unknown","stuck"):state["journal"][failure]=1
  if failure == "stale":data["/runner/status"]["watchdog"]["seconds_since_last_tick"]=181
  if failure == "ledger":state["ledger_reconciled"]=False
  if failure == "shadow":data["/execution/reconciliation/status"]["discrepancies_count"]=1
  if failure == "positions":state["open_positions_count"]=1
  if failure == "scheduler":data["/runner/status"]["is_running"]=False
  if failure == "live":state["execution_mode"]="LIVE"
  def handler(request):
    assert request.method == "GET"
    assert request.headers["X-API-Key"] == "test"
    return httpx.Response(200,json=data[request.url.path])
  with httpx.Client(base_url="http://localhost:8000",headers={"X-API-Key":"test"},transport=httpx.MockTransport(handler)) as client:
    result = burnin.collect(client,ist_datetime(2026,11,20,15,20),NSECalendar())
  assert result["passed"] is (failure is None)


def test_fourteen_sessions_exclude_weekends_and_cannot_erase_failures(tmp_path):
  calendar = NSECalendar()
  now = ist_datetime(2026,11,20,16,0)
  day = datetime(2026,11,20).date()
  rows = []
  while len(rows) < 14:
    if calendar.is_trading_day(day):
      rows.append({"session_date":day.isoformat(),"trading_session":True,"market_observed":True,"eod":True,"passed":True})
    day -= timedelta(days=1)
  assert burnin.count_clean_sessions(rows,now,calendar) == 14
  rows.append(dict(rows[0],passed=False))
  rows.append(dict(rows[0],passed=True))
  assert burnin.count_clean_sessions(rows,now,calendar) == 0
  assert burnin.count_clean_sessions(rows[1:14],now,calendar) == 0
  path = tmp_path / "burnin.jsonl"
  burnin.append_observation(path,rows[0],now,calendar)
  burnin.append_observation(path,dict(rows[0],passed=False),now,calendar)
  assert len(path.read_text().splitlines()) == 2


def test_sql_identifier_validation_rejects_hostile_schema(tmp_path):
  import sqlite3
  from app.core.database import init_db
  path = tmp_path / "malformed.db"
  with sqlite3.connect(path) as conn:
    conn.execute('CREATE TABLE "bad]name"(id INTEGER)')
  with pytest.raises(ValueError, match="Unsafe SQLite table identifier"):
    init_db("sqlite:///" + str(path))


def test_static_maintenance_rejects_unknown_table_and_live_mode(monkeypatch):
  from app.core.database import init_db
  from app.core.execution_guard import LiveTradingProhibitedError
  from scripts.paper_maintenance import delete_operational_table, count_operational_rows
  conn, _ = init_db("sqlite:///:memory:")
  cursor = conn.cursor()
  assert count_operational_rows(cursor, "orders") == 0
  with pytest.raises(KeyError):
    delete_operational_table(cursor, "orders; DROP TABLE positions")
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")
  with pytest.raises(LiveTradingProhibitedError):
    delete_operational_table(cursor, "orders")
  conn.close()


def test_reset_module_import_has_no_database_side_effects(monkeypatch):
  import importlib, sqlite3, shutil
  monkeypatch.setattr(sqlite3,"connect",lambda *a,**k: pytest.fail("Reset opened a database during import"))
  monkeypatch.setattr(shutil,"copy2",lambda *a,**k: pytest.fail("Reset created a backup during import"))
  module = importlib.import_module("scripts.reset_operational_data")
  assert "orders" in module.tables_to_clear


def test_historical_csv_export_and_data_dir_cli(tmp_path):
  import csv
  from datetime import date
  from app.core.database import init_db
  from scripts.download_historical_candles import export_historical_csv
  path = tmp_path / "source.db"
  conn, sessions = init_db("sqlite:///" + str(path))
  for day in (10,11):
    start = ist_datetime(2026,11,day,9,15)
    for minute in range(375):
      stamp = start + timedelta(minutes=minute)
      conn.execute("INSERT INTO market_candles(symbol,interval_minutes,timestamp_utc,open,high,low,close,volume,source) VALUES(?,?,?,?,?,?,?,?,?)",
                   ("TATASTEEL",1,stamp.isoformat(),"150","151","149","150",100,"ANGEL_SMARTAPI"))
  conn.commit()
  output = tmp_path / "csv"
  export_historical_csv(sessions,["TATASTEEL"],date(2026,11,10),date(2026,11,11),output)
  conn.close()
  with (output / "TATASTEEL_1m.csv").open() as stream:
    assert len(list(csv.DictReader(stream))) == 750
  assert validation.main(["--data-dir",str(output),"--train-sessions","1","--test-sessions","1","--output-dir",str(tmp_path / "reports")]) == 1
  report = json.loads((tmp_path / "reports/phase3_oos_summary.json").read_text())
  assert len(report["results"]) == 2
  assert report["status"] == "FAIL"
  assert report["inputs"][0]["sha256"]


def test_burnin_eod_observation_alone_cannot_claim_clean_session():
  now = ist_datetime(2026,11,20,16,0)
  rows = [{"session_date":"2026-11-20","trading_session":True,"market_observed":False,"eod":True,"passed":True}]
  assert burnin.count_clean_sessions(rows,now,NSECalendar()) == 0
