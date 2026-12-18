"""Unit tests for final 10x10 polish: tab-indicator GPU transform, option spread gate, and MetaEnsemble scheduling."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import pathlib
from types import SimpleNamespace
from unittest.mock import MagicMock

from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.core.database import UserRecord
from app.data.models import CandleBar
from app.data.option_chain import OptionContract
from app.services.daily_runner import ScheduledDailyRunner
from app.strategy.ensemble.allocator import SynthesizedEnsembleOrder
from app.strategy.options_momentum import NiftyOptionsMomentumEngine


def test_tab_indicator_uses_gpu_transform_and_html_synced():
  root = pathlib.Path(__file__).resolve().parents[2]
  fe = (root / "frontend" / "index.html").read_bytes()
  assert not (root / "dashboard" / "index.html").exists()
  css_text = (root / "frontend" / "assets" / "styles.css").read_text(encoding="utf-8")
  app_js = (root / "frontend" / "assets" / "app.js").read_text(encoding="utf-8")
  assert "will-change: transform, width;" in css_text
  assert "ind.style.transform = `translateX(${target.offsetLeft}px)`;" in app_js
  assert "onclick=" not in fe.decode("utf-8")


def test_options_tick_rejects_spread_too_wide(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "true")

  db_url = f"sqlite:///{tmp_path / 'spread_gate.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="GROWTH_20K", database_url=db_url)

  exp_str = (datetime.now(timezone.utc) + timedelta(days=3)).strftime("%d%b%Y").upper()
  contract = OptionContract(
      symbol=f"NIFTY{exp_str}24100CE",
      token="99001",
      name="NIFTY",
      strike=Decimal("24100"),
      option_type="CE",
      expiry=exp_str,
      lotsize=65,
      tick_size=Decimal("0.05"),
      exchange="NFO",
  )

  class FakeSpreadGateway:
    fno_paper_mode_only = True

    def get_margins(self):
      return SimpleNamespace(available_cash=Decimal("25000.00"))

    def find_budget_option(self, resolver, **kwargs):
      return contract, Decimal("25.00")

    def get_option_spread_pct(self, symbol_token: str):
      return Decimal("0.0250")  # 2.5% > 1.5% cap

  runner = ScheduledDailyRunner(
      config=cfg,
      auto_start=False,
      options_engine=NiftyOptionsMomentumEngine(),
      options_resolver=SimpleNamespace(get_nearest_expiry=lambda u: exp_str, get_contract_by_symbol=lambda s: contract),
      enable_options_runner=True,
  )
  runner.live_gateway = FakeSpreadGateway()

  base_ts = ist_datetime(2026, 11, 10, 9, 15)
  bars = []
  for i in range(25):
    ts = base_ts + timedelta(minutes=i)
    if i < 15:
      o, h, l, c, vol = Decimal("24000"), Decimal("24010"), Decimal("23990"), Decimal("24005"), 1000
    elif i == 24:
      o, h, l, c, vol = Decimal("24015"), Decimal("24080"), Decimal("24010"), Decimal("24075"), 5000
    else:
      o, h, l, c, vol = Decimal("24002"), Decimal("24008"), Decimal("23995"), Decimal("24004"), 1000
    bars.append(
        CandleBar(
            symbol="NIFTY",
            interval_minutes=1,
            timestamp_utc=ts,
            open=o,
            high=h,
            low=l,
            close=c,
            volume=vol,
            source="TEST",
        )
    )

  res = runner._job_options_tick_locked(now_utc=bars[-1].timestamp_utc, custom_nifty_bars=bars, expiry=exp_str)
  assert res["status"] == "SPREAD_TOO_WIDE"
  assert res["spread_pct"] == "0.0250"


def test_meta_ensemble_gating_respects_capital_tier_in_intraday_tick(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")

  # 1. MICRO_UNDER_5K (cash < 5000) does NOT enable VWAP_REVERSION or STAT_ARB -> ensemble skipped
  db_micro = f"sqlite:///{tmp_path / 'ens_micro.db'}"
  cfg_micro = load_app_config(execution_mode="PAPER", risk_profile_name="MICRO_UNDER_5K", database_url=db_micro)
  mock_ens = MagicMock()
  mock_ens.evaluate_ensemble.return_value = [
      SynthesizedEnsembleOrder(
          ensemble_order_id="ENS_1",
          symbol="RELIANCE",
          side="BUY",
          reference_price=Decimal("1250.00"),
          stop_loss_price=Decimal("1230.00"),
          target_price=Decimal("1280.00"),
          effective_conviction=Decimal("0.80"),
          participating_strategies=["VWAP_MEAN_REVERSION"],
          timestamp_utc=ist_datetime(2026, 11, 10, 10, 0),
          status="PROPOSED",
      )
  ]
  runner_micro = ScheduledDailyRunner(
      config=cfg_micro,
      auto_start=False,
      symbols_universe=["RELIANCE"],
      meta_ensemble=mock_ens,
  )

  base_ts = ist_datetime(2026, 11, 10, 9, 15)
  # Flat bars inside ORB so ORB does NOT trigger
  bars = [
      CandleBar(
          symbol="RELIANCE",
          interval_minutes=1,
          timestamp_utc=base_ts + timedelta(minutes=i),
          open=Decimal("1250"),
          high=Decimal("1255"),
          low=Decimal("1245"),
          close=Decimal("1250"),
          volume=10000,
          source="TEST",
      )
      for i in range(25)
  ]
  res_micro = runner_micro._job_intraday_tick_locked(
      now_utc=bars[-1].timestamp_utc,
      custom_bars_by_symbol={"RELIANCE": bars},
      symbols=["RELIANCE"],
  )
  assert res_micro["status"] == "SUCCESS"
  mock_ens.evaluate_ensemble.assert_not_called()

  # 2. GROWTH_20K enables VWAP_REVERSION -> ensemble IS evaluated and places order
  db_growth = f"sqlite:///{tmp_path / 'ens_growth.db'}"
  cfg_growth = load_app_config(execution_mode="PAPER", risk_profile_name="GROWTH_20K", database_url=db_growth)
  runner_growth = ScheduledDailyRunner(
      config=cfg_growth,
      auto_start=False,
      symbols_universe=["RELIANCE"],
      meta_ensemble=mock_ens,
  )
  with runner_growth.SessionLocal() as db:
    db.add(UserRecord(
        email="owner_ens_test@alphatrade.local",
        password_hash="test-hash",
        role="OWNER",
        execution_mode="PAPER",
        created_at_utc=bars[-1].timestamp_utc,
    ))
    db.commit()
  res_growth = runner_growth._job_intraday_tick_locked(
      now_utc=bars[-1].timestamp_utc,
      custom_bars_by_symbol={"RELIANCE": bars},
      symbols=["RELIANCE"],
  )
  assert res_growth["status"] == "SUCCESS"
  mock_ens.evaluate_ensemble.assert_called_once()
  assert len(res_growth["orders_placed"]) == 1
