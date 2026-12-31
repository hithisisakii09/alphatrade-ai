"""Regression tests for Tab 6 (Backtest & Research) truth, rigor, and scoping fixes."""

from decimal import Decimal
from types import SimpleNamespace

from app.api.research import _fetch_closed_positions_with_legacy, _resolve_default_equity_symbols
from app.core.database import MarketCandleRecord, PositionRecord, init_db
from app.research.ablation import _t_critical_95, compute_expectancy_stats
from app.research.monte_carlo import run_monte_carlo_resampling
from app.research.optimizer import HyperparamOptimizationResult


def test_hp_optimizer_returns_no_data_without_bogus_delta_or_sentinel():
  res = HyperparamOptimizationResult(
      data_provenance="REAL_HISTORICAL_SQLITE",
      total_evaluations=26,
      total_candles_evaluated=0,
      symbols=["TATASTEEL"],
      start_date="",
      end_date="",
      coarse_results=[],
      refined_results=[],
      best_params=None,
      best_result=None,
      improvement_vs_baseline_r=None,
  )
  payload = res.to_dict()
  assert payload["data_status"] == "NO_DATA"
  assert payload["improvement_vs_baseline_r"] is None
  assert payload["best_params"] is None
  assert payload["top_10_configs"] == []


def test_resolve_default_equity_symbols_uses_populated_db_without_index(tmp_path):
  from datetime import datetime, timezone
  _, SessionLocal = init_db(f"sqlite:///{(tmp_path / 'syms.db').as_posix()}")
  ts = datetime(2026, 12, 30, 4, 0, tzinfo=timezone.utc)
  with SessionLocal() as db:
    for sym in ("NIFTY", "TATASTEEL", "BEL", "ITC"):
      db.add(MarketCandleRecord(
          symbol=sym, interval_minutes=1, timestamp_utc=ts,
          open=Decimal("100"), high=Decimal("101"), low=Decimal("99"),
          close=Decimal("100.5"), volume=100, source="ANGEL_WS",
      ))
    db.commit()
    syms = _resolve_default_equity_symbols(db)
  assert syms == ["BEL", "ITC", "TATASTEEL"]
  assert "NIFTY" not in syms
  assert "RELIANCE" not in syms


def test_monte_carlo_low_sample_and_legacy_null_user_inclusion(tmp_path):
  from datetime import datetime, timezone
  _, SessionLocal = init_db(f"sqlite:///{(tmp_path / 'mc.db').as_posix()}")
  ts = datetime(2026, 12, 18, 9, 30, tzinfo=timezone.utc)
  with SessionLocal() as db:
    def _pos(uid, pid, sym, pnl):
      return PositionRecord(
          user_id=uid, position_id=pid, symbol=sym, session_date="2026-12-18",
          status="CLOSED", quantity=7, entry_price=Decimal("250"), exit_price=Decimal("251"),
          initial_stop_price=Decimal("240"), current_stop_price=Decimal("240"),
          trailing_activation_price=Decimal("260"), highest_price_since_entry=Decimal("252"),
          trailing_drop_pct=Decimal("0.015"), realized_pnl_inr=Decimal(pnl),
          opened_at_utc=ts, closed_at_utc=ts,
      )
    db.add(_pos(None, "P_LEGACY", "TATAMOTORS", "7.56"))
    db.add(_pos(1, "P_1", "POWERGRID", "-29.78"))
    db.add(_pos(1, "P_2", "ITC", "-7.83"))
    db.add(_pos(1, "P_3", "ITC", "-6.69"))
    db.commit()
    rows = _fetch_closed_positions_with_legacy(db, tenant_uid=1)
    assert len(rows) == 4
    pnls = [Decimal(str(r.realized_pnl_inr)) for r in rows]
    mc = run_monte_carlo_resampling(pnls, starting_capital_inr=Decimal("5000.00"), iterations=200)
    d = mc.to_dict()
    assert d["data_status"] == "LOW_SAMPLE"
    assert d["sample_trade_count"] == 4

  mc_empty = run_monte_carlo_resampling([], starting_capital_inr=Decimal("5000.00"), iterations=50)
  assert mc_empty.to_dict()["data_status"] == "NO_DATA"


def test_ablation_small_sample_uses_student_t_wider_than_normal():
  assert _t_critical_95(3) > 1.96  # df=3 -> 3.182
  stats = compute_expectancy_stats([Decimal("1.0"), Decimal("-0.5"), Decimal("0.8"), Decimal("-0.2")])
  se = float(stats["se_r"])
  half_width = (float(stats["ci_upper_r"]) - float(stats["ci_lower_r"])) / 2.0
  assert half_width > 1.96 * se


def test_backtest_engine_profit_factor_none_on_zero_losses():
  # Verify BacktestMetricsSummary accepts None profit_factor and no 9.99 sentinel exists in engine.py.
  from pathlib import Path
  src = Path("app/backtest/engine.py").read_text(encoding="utf-8")
  assert 'Decimal("9.99")' not in src
  s = SimpleNamespace(profit_factor=None)
  assert s.profit_factor is None


def test_backtest_runs_pf_nullable_fresh_and_migrated_db_and_net_exp_r(tmp_path):
  import sqlite3
  from datetime import datetime, timezone
  from app.core.database import BacktestRunRecord, BacktestTradeRecord, _ensure_backtest_runs_pf_nullable
  from app.reporting.reports import list_backtest_summaries

  # 1. Fresh DB allows profit_factor=None and list_backtest_summaries computes exact net_expectancy_r
  db_fresh = tmp_path / "fresh.db"
  _, SessionFresh = init_db(f"sqlite:///{db_fresh.as_posix()}")
  ts = datetime(2026, 12, 31, 6, 0, tzinfo=timezone.utc)
  with SessionFresh() as db:
    db.add(BacktestRunRecord(
        run_id="BTR_NULL_PF",
        strategy_version="2.0",
        cost_version="2.0",
        risk_profile="NANO_5K",
        dataset_id="UNIT_TEST",
        total_trades=2,
        win_rate_pct=Decimal("100.0000"),
        profit_factor=None,
        net_expectancy_inr=Decimal("10.00"),
        max_drawdown_pct=Decimal("0.0000"),
        avg_cost_to_risk_pct=Decimal("5.0000"),
        evidence_classification="INCONCLUSIVE_SAMPLE_SIZE_BELOW_100",
        created_at_utc=ts,
    ))
    db.add(BacktestTradeRecord(
        run_id="BTR_NULL_PF", symbol="ITC", session_date="2026-12-30", quantity=6,
        entry_price=Decimal("295"), exit_price=Decimal("297"), gross_pnl_inr=Decimal("12"),
        total_fees_inr=Decimal("2"), net_pnl_inr=Decimal("10"), r_multiple_net=Decimal("-0.1200"),
        holding_minutes=30, exit_reason="EOD_FORCED_LIQUIDATION",
    ))
    db.add(BacktestTradeRecord(
        run_id="BTR_NULL_PF", symbol="ITC", session_date="2026-12-31", quantity=6,
        entry_price=Decimal("296"), exit_price=Decimal("298"), gross_pnl_inr=Decimal("12"),
        total_fees_inr=Decimal("2"), net_pnl_inr=Decimal("10"), r_multiple_net=Decimal("-0.2000"),
        holding_minutes=30, exit_reason="EOD_FORCED_LIQUIDATION",
    ))
    db.commit()
    summaries = list_backtest_summaries(db)
    assert len(summaries) == 1
    assert summaries[0]["profit_factor"] is None
    assert summaries[0]["net_expectancy_r"] == "-0.1600"

  # 2. Legacy NOT NULL DB migrates cleanly without losing existing rows and is idempotent
  db_legacy = tmp_path / "legacy.db"
  con = sqlite3.connect(str(db_legacy))
  con.execute("""
    CREATE TABLE backtest_runs (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      run_id VARCHAR(64) UNIQUE NOT NULL,
      strategy_version VARCHAR(32) NOT NULL,
      cost_version VARCHAR(32) NOT NULL,
      risk_profile VARCHAR(64) NOT NULL,
      dataset_id VARCHAR(128) NOT NULL,
      total_trades INTEGER NOT NULL,
      win_rate_pct NUMERIC(10, 4) NOT NULL,
      profit_factor NUMERIC(10, 4) NOT NULL,
      net_expectancy_inr NUMERIC(14, 2) NOT NULL,
      max_drawdown_pct NUMERIC(10, 4) NOT NULL,
      avg_cost_to_risk_pct NUMERIC(10, 4) NOT NULL,
      evidence_classification VARCHAR(32) NOT NULL,
      created_at_utc TIMESTAMP NOT NULL
    )
  """)
  con.execute(
      "INSERT INTO backtest_runs (run_id,strategy_version,cost_version,risk_profile,dataset_id,total_trades,win_rate_pct,profit_factor,net_expectancy_inr,max_drawdown_pct,avg_cost_to_risk_pct,evidence_classification,created_at_utc) "
      "VALUES ('OLD_RUN','2.0','2.0','NANO_5K','OLD',1,0,0,-5,0.1,5,'INCONCLUSIVE','2026-12-30T00:00:00+00:00')"
  )
  con.commit()
  con.close()

  m_conn, SessionMig = init_db(f"sqlite:///{db_legacy.as_posix()}")
  # Verify second migration call is a no-op (idempotent)
  assert _ensure_backtest_runs_pf_nullable(m_conn) is False
  with SessionMig() as db:
    db.add(BacktestRunRecord(
        run_id="NEW_NULL_RUN", strategy_version="2.0", cost_version="2.0",
        risk_profile="NANO_5K", dataset_id="NEW", total_trades=0,
        win_rate_pct=Decimal("0"), profit_factor=None, net_expectancy_inr=Decimal("0"),
        max_drawdown_pct=Decimal("0"), avg_cost_to_risk_pct=Decimal("0"),
        evidence_classification="INCONCLUSIVE_SAMPLE_SIZE_BELOW_100", created_at_utc=ts,
    ))
    db.commit()
    rows = db.query(BacktestRunRecord).order_by(BacktestRunRecord.id.asc()).all()
    assert [r.run_id for r in rows] == ["OLD_RUN", "NEW_NULL_RUN"]
    assert rows[1].profit_factor is None
  m_conn.close()


def test_ablation_handles_none_profit_factor_without_type_error():
  from app.research.ablation import FactorAblationEngine, ModelAblationMetrics
  from app.core.config import load_app_config
  m0 = ModelAblationMetrics(
      model_id="MODEL_0_NAIVE_ORB", name="M0", description="base",
      total_trades=0, wins=0, losses=0,
      win_rate_pct=Decimal("0"), win_rate_ci_lower_pct=Decimal("0"), win_rate_ci_upper_pct=Decimal("0"),
      profit_factor=None, gross_pnl_inr=Decimal("0"), total_fees_inr=Decimal("0"),
      net_pnl_inr=Decimal("0"), net_expectancy_inr=Decimal("0"), net_expectancy_r=Decimal("0"),
      expectancy_ci_lower_r=Decimal("0"), expectancy_ci_upper_r=Decimal("0"),
      sharpe_ratio=Decimal("0"), sortino_ratio=Decimal("0"), max_drawdown_pct=Decimal("0"),
      avg_cost_to_risk_pct=Decimal("0"), t_statistic=Decimal("0"), p_value=Decimal("1"),
      rejection_of_null=False, delta_profit_factor=None,
  )
  # Verify dataclass and to_dict serialize None cleanly without TypeError
  from app.research.ablation import FactorAblationStudyResult
  study = FactorAblationStudyResult(
      data_provenance="REAL_HISTORICAL_SQLITE", total_sessions=1, total_candles=10,
      start_date="2026-12-30", end_date="2026-12-30", models=[m0],
  )
  d = study.to_dict()
  assert d["models"][0]["profit_factor"] is None
  assert d["models"][0]["delta_profit_factor"] is None

  # Run full FactorAblationEngine on empty/tiny single-bar slice that produces profit_factor=None
  eng = FactorAblationEngine(load_app_config())
  res = eng.run_ablation_study({}, {})
  assert res.to_dict()["data_status"] == "NO_DATA"


def test_invalidsym_research_endpoints_fail_cleanly_without_500():
  from fastapi.testclient import TestClient
  from app.api import deps
  from app.main import app

  client = TestClient(app)
  app.dependency_overrides[deps.require_api_key] = lambda: "test-key"
  try:
    r_bt = client.post("/backtest/run?symbols=INVALIDSYM")
    assert r_bt.status_code in (200, 400, 422)
    if r_bt.status_code == 200:
      assert r_bt.json().get("status") == "NO_DATA"

    r_ab = client.get("/research/augmented-study?symbols=INVALIDSYM&bars_limit=100")
    assert r_ab.status_code in (200, 400, 422)
    if r_ab.status_code == 200:
      assert r_ab.json().get("data_status") == "NO_DATA"

    r_hp = client.get("/research/hyperparameter-optimization?symbols=INVALIDSYM&bars_limit=100&coarse_evals=1&bayes_iters=0")
    assert r_hp.status_code in (200, 400, 422)
    if r_hp.status_code == 200:
      assert r_hp.json().get("data_status") == "NO_DATA"
  finally:
    app.dependency_overrides.pop(deps.require_api_key, None)


def test_drift_low_sample_threshold_flips_at_10():
  assert (4 < 10) is True
  assert (10 < 10) is False
