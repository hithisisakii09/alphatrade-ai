"""Unit tests for the 5 autonomous-trading wiring and SL-M safety fixes."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
import httpx

from app.compliance.worm_logger import SEBIWORMTradeLogger
from app.core.clock import ist_datetime
from app.core.config import load_app_config
from app.core.database import OrderRecord, PositionRecord
from app.data.models import CandleBar
from app.data.option_chain import OptionContract
from app.data.providers import YahooFinanceDataProvider
from app.execution.gateway import BrokerOrderResponse, LiveAngelSmartAPIGateway
from app.market.regime import MarketRegime, RegimeState, VolatilityRegimeClassifier
from app.services.capital_router import CapitalTierRouter
from app.services.daily_runner import ScheduledDailyRunner
from app.strategy.options_momentum import NiftyOptionsMomentumEngine


def _make_nifty_bars(base_dt: datetime, count: int = 25, breakout: bool = True) -> list[CandleBar]:
  bars: list[CandleBar] = []
  for i in range(count):
    ts = base_dt + timedelta(minutes=i)
    if i < 15:
      o, h, l, c = Decimal("24000"), Decimal("24010"), Decimal("23990"), Decimal("24005")
      vol = 1000
    elif breakout and i == count - 1:
      o, h, l, c = Decimal("24015"), Decimal("24080"), Decimal("24010"), Decimal("24075")
      vol = 5000
    else:
      o, h, l, c = Decimal("24002"), Decimal("24008"), Decimal("23995"), Decimal("24004")
      vol = 1000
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
  return bars


def test_capital_tier_blocks_live_options_when_micro_under_5k(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "false")

  db_url = f"sqlite:///{tmp_path / 'tier_block.db'}"
  cfg = load_app_config(execution_mode="LIVE", risk_profile_name="NANO_5K", database_url=db_url)

  def handler(request: httpx.Request) -> httpx.Response:
    if "getRMS" in str(request.url):
      return httpx.Response(200, json={"status": True, "data": {"availablecash": "3500.00", "net": "3500.00"}})
    return httpx.Response(404)

  gw = LiveAngelSmartAPIGateway(
      jwt_token="MOCK_JWT",
      http_client=httpx.Client(transport=httpx.MockTransport(handler)),
      order_journal_path=str(tmp_path / "journal.sqlite3"),
  )
  gw._rate_limiter.wait = lambda: None
  # Force live F&O mode on gateway to verify CapitalTierRouter still blocks MICRO_UNDER_5K
  gw.fno_paper_mode_only = False

  runner = ScheduledDailyRunner(
      config=cfg,
      auto_start=False,
      options_engine=NiftyOptionsMomentumEngine(),
      options_resolver=SimpleNamespace(get_nearest_expiry=lambda u: "01DEC2026"),
      enable_options_runner=True,
  )
  runner.live_gateway = gw

  ts = ist_datetime(2026, 11, 10, 9, 40)
  res = runner._job_options_tick_locked(now_utc=ts, custom_nifty_bars=_make_nifty_bars(ist_datetime(2026, 11, 10, 9, 15)))
  assert res["status"] == "FNO_BLOCKED_BY_CAPITAL_TIER"
  assert res["tier"] == "MICRO_UNDER_5K"
  gw.close()


def test_options_tick_runs_cleanly_with_yfinance_provider(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "true")

  db_url = f"sqlite:///{tmp_path / 'yf_opts.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="GROWTH_20K", database_url=db_url)

  yf_provider = YahooFinanceDataProvider()
  sample_bars = _make_nifty_bars(ist_datetime(2026, 11, 10, 9, 15), count=25, breakout=False)
  monkeypatch.setattr(yf_provider, "fetch_1m_candles", lambda symbol, start_utc, end_utc: sample_bars)

  mock_gw = SimpleNamespace(
      fno_paper_mode_only=True,
      get_margins=lambda: SimpleNamespace(available_cash=Decimal("25000.00")),
  )
  runner = ScheduledDailyRunner(
      config=cfg,
      auto_start=False,
      options_engine=NiftyOptionsMomentumEngine(),
      options_resolver=SimpleNamespace(get_nearest_expiry=lambda u: "01DEC2026"),
      enable_options_runner=True,
  )
  runner.provider = yf_provider
  runner.live_gateway = mock_gw

  ts = ist_datetime(2026, 11, 10, 9, 40)
  res = runner.job_options_tick(now_utc=ts)
  assert res["status"] in ("NO_BREAKOUT", "NO_NIFTY_DATA")


def test_slm_already_filled_skips_duplicate_market_sell(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "LIVE")
  monkeypatch.setenv("ALPHATRADE_LIVE_CONFIRMATION", "I_ACCEPT_FINANCIAL_RISK")

  db_url = f"sqlite:///{tmp_path / 'slm_race.db'}"
  cfg = load_app_config(execution_mode="LIVE", risk_profile_name="STANDARD_RESEARCH_100K", database_url=db_url)

  placed_orders: list = []
  cancelled_ids: list[str] = []

  class FakeLiveGateway:
    name = "FAKE_LIVE"

    def get_margins(self):
      return SimpleNamespace(available_cash=Decimal("100000.00"))

    def get_order_status(self, broker_order_id: str):
      if broker_order_id == "SLM_123":
        return BrokerOrderResponse(
            broker_order_id="SLM_123",
            client_order_id="LIVE_SLM_RELIANCE",
            symbol="RELIANCE",
            side="SELL",
            quantity=10,
            filled_quantity=10,
            average_price=Decimal("98.50"),
            status="FILLED",
            rejection_reason=None,
            timestamp_utc=datetime.now(timezone.utc),
        )
      return None

    def cancel_order(self, broker_order_id: str):
      cancelled_ids.append(broker_order_id)
      return BrokerOrderResponse(broker_order_id=broker_order_id, client_order_id=broker_order_id, symbol="RELIANCE", side="SELL", quantity=10, filled_quantity=0, average_price=Decimal("0"), status="CANCELLED", rejection_reason=None, timestamp_utc=datetime.now(timezone.utc))

    def place_order(self, req):
      placed_orders.append(req)
      return BrokerOrderResponse(broker_order_id="DUP_EXIT", client_order_id=req.idempotency_key, symbol=req.symbol, side=req.side, quantity=req.quantity, filled_quantity=req.quantity, average_price=req.price, status="FILLED", rejection_reason=None, timestamp_utc=datetime.now(timezone.utc))

  runner = ScheduledDailyRunner(config=cfg, auto_start=False, symbols_universe=["RELIANCE"])
  runner.live_gateway = FakeLiveGateway()
  runner._protective_slm_orders["RELIANCE"] = "SLM_123"

  base_ts = ist_datetime(2026, 11, 10, 9, 15)
  bars: list[CandleBar] = []
  for i in range(25):
    ts = base_ts + timedelta(minutes=i)
    # 09:15-09:29 ORB around 100..105; final bar drops below stop 99 -> triggers stop exit
    if i == 24:
      o, h, l, c = Decimal("99.50"), Decimal("99.50"), Decimal("97.00"), Decimal("97.50")
    else:
      o, h, l, c = Decimal("102.00"), Decimal("105.00"), Decimal("100.00"), Decimal("103.00")
    bars.append(
        CandleBar(
            symbol="RELIANCE",
            interval_minutes=1,
            timestamp_utc=ts,
            open=o,
            high=h,
            low=l,
            close=c,
            volume=10000,
            source="TEST",
        )
    )

  session_date = "2026-11-10"
  with runner.SessionLocal() as db:
    db.add(
        PositionRecord(
            position_id="POS_REL_1",
            symbol="RELIANCE",
            session_date=session_date,
            status="OPEN",
            quantity=10,
            entry_price=Decimal("105.00"),
            initial_stop_price=Decimal("99.00"),
            current_stop_price=Decimal("99.00"),
            trailing_activation_price=Decimal("114.00"),
            trailing_activated=False,
            highest_price_since_entry=Decimal("106.00"),
            trailing_drop_pct=Decimal("0.015"),
            opened_at_utc=ist_datetime(2026, 11, 10, 9, 31),
        )
    )
    db.commit()

  res = runner._job_intraday_tick_locked(
      now_utc=bars[-1].timestamp_utc,
      custom_bars_by_symbol={"RELIANCE": bars},
      symbols=["RELIANCE"],
  )
  assert res["status"] == "SUCCESS"
  assert placed_orders == []
  assert cancelled_ids == []
  assert len(res["positions_closed"]) == 1
  assert Decimal(res["positions_closed"][0]["exit_price"]) <= Decimal("98.50")

  with runner.SessionLocal() as db:
    pos = db.query(PositionRecord).filter_by(position_id="POS_REL_1").first()
    assert pos is not None and pos.status == "CLOSED"
    sell_orders = db.query(OrderRecord).filter_by(symbol="RELIANCE", side="SELL").all()
    assert len(sell_orders) == 1
    assert sell_orders[0].reference_price == Decimal("98.50")


def test_capital_tier_router_writes_valid_worm_chain(tmp_path):
  worm = SEBIWORMTradeLogger(log_dir=str(tmp_path), log_filename="worm_audit.jsonl")
  router = CapitalTierRouter(worm_logger=worm)

  ts = ist_datetime(2026, 11, 10, 9, 10)
  decision = router.evaluate_and_lock(Decimal("25000.00"), now_utc=ts)
  assert decision.tier_name == "GROWTH_20K"
  assert len(worm._chain) == 1
  entry = worm._chain[0]
  assert entry.event_type == "CAPITAL_TIER_LOCKED"
  assert entry.cl_ord_id == "TIER_2026-11-10"
  assert entry.symbol == "GROWTH_20K"
  assert entry.side == "INFO"
  assert worm.verify_chain().is_valid is True


def test_options_tick_fits_hmm_once_and_rejects_excessive_fee(monkeypatch, tmp_path):
  monkeypatch.setenv("ALPHATRADE_EXECUTION_MODE", "PAPER")
  monkeypatch.setenv("ALPHATRADE_FNO_PAPER_ONLY", "true")

  db_url = f"sqlite:///{tmp_path / 'opts_fee.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="GROWTH_20K", database_url=db_url)

  fit_calls = 0

  def counting_fit(self, closes, highs, lows):
    nonlocal fit_calls
    fit_calls += 1
    self._trained = True

  monkeypatch.setattr(VolatilityRegimeClassifier, "fit", counting_fit)
  monkeypatch.setattr(
      VolatilityRegimeClassifier,
      "predict_current",
      lambda self: RegimeState(
          regime=MarketRegime.TRENDING_LOW_VOL,
          calm_prob=0.85,
          normal_prob=0.10,
          bear_prob=0.05,
          bull_prob=0.85,
          current_volatility=0.001,
          transition_confidence=0.90,
      ),
  )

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

  placed_orders = []
  prefer_high_delta_seen: list[bool] = []

  class FakeOptionsGateway:
    fno_paper_mode_only = True

    def get_margins(self):
      return SimpleNamespace(available_cash=Decimal("25000.00"))

    def find_budget_option(
        self,
        resolver,
        available_cash,
        spot,
        target_price=None,
        option_type="CE",
        expiry=None,
        min_premium=Decimal("3.00"),
        prefer_high_delta=False,
    ):
      prefer_high_delta_seen.append(prefer_high_delta)
      # Low premium (Rs. 4 * 65 = Rs. 260 notional) triggers > 1.5% round-trip fee cap
      return contract, Decimal("5.00")

    def place_order(self, req):
      placed_orders.append(req)
      return BrokerOrderResponse(broker_order_id="OPT_1", client_order_id=req.idempotency_key, symbol=req.symbol, side=req.side, quantity=req.quantity, filled_quantity=req.quantity, average_price=req.price, status="FILLED", rejection_reason=None, timestamp_utc=datetime.now(timezone.utc))

  runner = ScheduledDailyRunner(
      config=cfg,
      auto_start=False,
      options_engine=NiftyOptionsMomentumEngine(),
      options_resolver=SimpleNamespace(get_nearest_expiry=lambda u: exp_str, get_contract_by_symbol=lambda s: contract),
      enable_options_runner=True,
  )
  runner.live_gateway = FakeOptionsGateway()
  monkeypatch.setattr(runner.cost_engine, "estimate_fno_option_roundtrip_cost", lambda qty, price: (Decimal(qty) * price) * Decimal("0.025"))

  ts = ist_datetime(2026, 11, 10, 9, 40)
  bars = _make_nifty_bars(ist_datetime(2026, 11, 10, 9, 15), count=25, breakout=True)
  res = runner._job_options_tick_locked(now_utc=ts, custom_nifty_bars=bars, expiry=exp_str)

  assert fit_calls == 1
  assert prefer_high_delta_seen == [True]
  assert res["status"] == "FEE_TO_NOTIONAL_EXCEEDED"
  assert placed_orders == []
