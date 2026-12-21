"""Shared dependencies, singletons, and lifecycle management for API routers."""

from datetime import datetime, date, timezone, timedelta
from decimal import Decimal
import logging
import secrets
import os
import sqlite3
import threading
from typing import Any

from fastapi import Depends, HTTPException, Request, Security, status
from fastapi.security import APIKeyHeader

from app.core.clock import NSECalendar, to_ist
from app.core.config import load_app_config
from app.core.database import (
    BacktestTradeRecord,
    DataQualityEventRecord,
    MarketCandleRecord,
    OrderRecord,
    PortfolioSnapshotRecord,
    PositionRecord,
    TradeSignalRecord,
    UserRecord,
    init_db,
    _db_lock,
)
from app.core.security import SecurityConfigError, decode_access_token
from jwt import InvalidTokenError
from app.core.execution_guard import is_live_mode_authorized
from app.core.money import to_decimal, round_paise
from app.core.universe import NANO_5K_SYMBOLS
from app.data.models import CandleBar
from app.data.option_chain import AngelOptionChainResolver
from app.data.streaming import (
    BinaryPacketParser,
    StreamingFeedHandler,
    StreamingTickPacket,
    SUBSCRIPTION_MODE_SNAPQUOTE,
    EXCHANGE_NSE_CM,
)
from app.execution.algo_slicer import (
    AlgoExecutionCoordinator,
    DynamicVWAPExecutionEngine,
    ParentOrderRequest,
    TWAPExecutionEngine,
)
from app.execution.costs import NSECostEngine
from app.execution.order_journal import OrderDispatchJournal
from app.execution.gateway import (
    BrokerOrderRequest,
    LiveAngelSmartAPIGateway,
    MockAngelSmartAPIGateway,
    PaperBrokerGateway,
    SmartOrderRouter,
)
from app.execution.impact import ExecutionAnalyticsEngine
from app.execution.paper_broker import PaperBroker
from app.execution.shadow_reconciler import RealTimeShadowReconciler
from app.execution.tca import (
    ExecutionSliceFill,
    compute_implementation_shortfall,
)
from app.market.microstructure import (
    MicrostructureLiquidityGate,
    OrderBookDepth,
    OrderBookLevel,
    analyze_order_book,
)
from app.market.regime import MarketRegime, RegimeState, VolatilityRegimeClassifier
from app.portfolio.ledger import PortfolioLedger
from app.reporting.analytics import compute_trade_analytics, generate_trade_journal_csv
from app.reporting.reports import generate_daily_report, list_backtest_summaries
from app.research.ablation import run_augmented_factor_ablation_from_db
from app.research.monte_carlo import run_monte_carlo_resampling
from app.research.optimizer import run_hyperparameter_optimization
from app.risk.allocation import RiskParityAllocator
from app.risk.engine import RiskEngine
from app.risk.margin_stress import IntradayMarginStressEngine
from app.risk.var import PortfolioVaREngine
from app.services.daily_runner import ScheduledDailyRunner
from app.services.notifications import WebhookNotificationService
from app.services.preflight import GateStatus, PreFlightReadinessEngine
from app.services.recovery import HotStateSnapshotManager
from app.strategy.ensemble import MetaStrategyEnsemble
from app.strategy.options_momentum import NiftyOptionsMomentumEngine

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# API Key Authentication Dependency
# ---------------------------------------------------------------------------
_api_key_header_scheme = APIKeyHeader(name="X-API-Key", auto_error=False)


def require_api_key(request: Request, api_key: str | None = Security(_api_key_header_scheme)) -> None:
  """Authenticate via legacy X-API-Key / operator Bearer token or per-user JWT (Bearer or HttpOnly cookie)."""
  expected = os.environ.get("ALPHATRADE_API_KEY", "").strip()
  authorization = request.headers.get("Authorization", "")
  bearer = authorization[7:].strip() if authorization.lower().startswith("bearer ") else ""
  cookie_jwt = (request.cookies.get("alphatrade_session") or "").strip()
  supplied = api_key or bearer

  if expected and supplied and secrets.compare_digest(supplied.encode(), expected.encode()):
    request.state.auth_principal = {
        "auth_type": "api_key",
        "role": "OPERATOR",
        "user_id": None,
        "email": None,
    }
    return

  jwt_token = bearer or cookie_jwt
  if jwt_token:
    try:
      claims = decode_access_token(jwt_token)
      user_id = int(claims["sub"])
      with _SessionLocal() as db:
        user = db.query(UserRecord).filter(UserRecord.id == user_id).first()
        if user is not None and getattr(user, "is_active", True):
          if (
              not bearer
              and cookie_jwt
              and request.method.upper() in ("POST", "PUT", "PATCH", "DELETE")
              and request.headers.get("X-Requested-With") != "AlphaTrade"
          ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="CSRF header required for cookie-authenticated mutations.",
            )
          request.state.auth_principal = {
              "auth_type": "jwt",
              "user_id": user.id,
              "email": user.email,
              "role": user.role,
              "execution_mode": user.execution_mode,
          }
          return
    except (InvalidTokenError, SecurityConfigError, KeyError, ValueError):
      pass

  raise HTTPException(
      status_code=status.HTTP_401_UNAUTHORIZED,
      detail="Invalid or missing API credentials.",
  )


def require_owner(request: Request, _: None = Depends(require_api_key)) -> dict[str, Any]:
  """Allow only operator X-API-Key/Bearer or OWNER JWTs; return 403 for USER JWTs."""
  principal = getattr(request.state, "auth_principal", None)
  if principal is None or (
      principal.get("auth_type") != "api_key" and principal.get("role") != "OWNER"
  ):
    raise HTTPException(
        status_code=status.HTTP_403_FORBIDDEN,
        detail="Owner or operator privileges are required for this operation.",
    )
  return principal


def get_tenant_user_id(request: Request) -> int | None:
  """Returns user_id for non-owner USER JWTs so queries are strictly tenant-scoped."""
  principal = getattr(request.state, "auth_principal", None)
  if principal and principal.get("auth_type") == "jwt" and principal.get("role") != "OWNER":
    uid = principal.get("user_id")
    return int(uid) if uid is not None else None
  return None


def get_portfolio_ledger_scope(db, tenant_user_id: int | None) -> tuple[int | None, bool]:
  """Use a tenant's ledger, or the OWNER ledger plus unowned legacy positions."""
  if tenant_user_id is not None:
    return tenant_user_id, False
  owner = db.query(UserRecord).filter(UserRecord.role == "OWNER").first()
  if owner is None:
    return None, False
  return int(owner.id), True


# ---------------------------------------------------------------------------
# Core Singletons & Configuration
# ---------------------------------------------------------------------------
_runtime: dict[str, Any] = {}
_runtime_lock = threading.RLock()


class _RuntimeRef:
  """Stable references shared by routers; runtime is created by app lifespan."""
  def __init__(self, name):
    object.__setattr__(self, "_name", name)

  def _resolve(self):
    if not _runtime:
      if os.environ.get("ALPHATRADE_TESTING") == "1":
        initialize_runtime()
      else:
        raise HTTPException(status_code=503, detail="Application startup is incomplete.")
    return _runtime[self._name]

  def __getattr__(self, name):
    return getattr(self._resolve(), name)

  def __setattr__(self, name, value):
    setattr(self._resolve(), name, value)

  def __delattr__(self, name):
    delattr(self._resolve(), name)

  def __call__(self, *args, **kwargs):
    return self._resolve()(*args, **kwargs)

  def __bool__(self):
    return bool(self._resolve())


def initialize_runtime() -> None:
  with _runtime_lock:
    if _runtime:
      return
    _cfg = load_app_config()
    _dispatch_journal = OrderDispatchJournal(_cfg.order_journal_path, database_url=_cfg.database_url)
    _engine, _SessionLocal = init_db(_cfg.database_url)
    _calendar = NSECalendar()

    _LIVE_1K_SYMBOLS = ["TATASTEEL", "NTPC", "POWERGRID", "WIPRO", "ITC", "TATAMOTORS"]
    _symbols_for_profile = (
        list(NANO_5K_SYMBOLS)
        if _cfg.active_risk_profile == "NANO_5K"
        else _LIVE_1K_SYMBOLS
        if _cfg.active_risk_profile == "ASYMMETRIC_25PCT_MOMENTUM"
        else None
    )

    # Initialize daily runner with auto_start=False (startup handled by lifespan)
    _daily_runner = ScheduledDailyRunner(
        config=_cfg,
        auto_start=False,
        symbols_universe=_symbols_for_profile,
    )

    # Smart Order Router & Gateways
    _sor = SmartOrderRouter(default_gateway="PAPER_INTERNAL")
    _paper_gw = PaperBrokerGateway(name="PAPER_INTERNAL")
    _mock_angel_gw = MockAngelSmartAPIGateway(name="ANGEL_SMARTAPI_MOCK")
    _sor.register_gateway(_paper_gw)
    _sor.register_gateway(_mock_angel_gw)
    if _daily_runner.live_gateway:
      _sor.register_gateway(_daily_runner.live_gateway)
      _sor.default_gateway = _daily_runner.live_gateway.name

    _shadow_reconciler = RealTimeShadowReconciler(gateway=_daily_runner.live_gateway or _paper_gw)
    _algo_coordinator = AlgoExecutionCoordinator()

    # ---------------------------------------------------------------------------
    # Demo fixtures are loaded only when DEMO_MODE is explicitly enabled.
    # ---------------------------------------------------------------------------
    _demo_mode = (
        os.environ.get("DEMO_MODE", "false")
        .lower() in ("true", "1", "yes")
    )

    _streaming_handler = StreamingFeedHandler()

    if _demo_mode:
      _now_utc = datetime.now(timezone.utc)
      _sample_twap_parent = ParentOrderRequest(
          parent_order_id="ALGO_TWAP_RELIANCE_001",
          symbol="RELIANCE",
          side="BUY",
          total_quantity=500,
          start_time_utc=_now_utc,
          end_time_utc=_now_utc + timedelta(minutes=15),
          algo_type="TWAP",
          num_slices=5,
          arrival_price=Decimal("2850.00"),
          decision_price=Decimal("2848.50"),
      )
      _sample_twap_engine = TWAPExecutionEngine(_sample_twap_parent)
      _sample_twap_engine.record_slice_fill(
          slice_id="ALGO_TWAP_RELIANCE_001_S01",
          filled_quantity=100,
          average_price=Decimal("2851.20"),
          broker_order_id="PB_ORD_SAMPLE_01",
          timestamp_utc=_now_utc,
          fee_inr=Decimal("4.00"),
      )
      _sample_twap_engine.record_slice_fill(
          slice_id="ALGO_TWAP_RELIANCE_001_S02",
          filled_quantity=100,
          average_price=Decimal("2851.80"),
          broker_order_id="PB_ORD_SAMPLE_02",
          timestamp_utc=_now_utc + timedelta(minutes=3),
          fee_inr=Decimal("4.00"),
      )
      _algo_coordinator.register_algorithm(_sample_twap_engine)

      _streaming_handler.register_instrument("RELIANCE", "2885")
      _streaming_handler.register_instrument("TCS", "11536")
      _streaming_handler.register_instrument("INFY", "1594")

      _sample_bids = [
          OrderBookLevel(price=Decimal("2850.00"), quantity=450, orders_count=5),
          OrderBookLevel(price=Decimal("2849.50"), quantity=600, orders_count=8),
          OrderBookLevel(price=Decimal("2849.00"), quantity=1200, orders_count=14),
          OrderBookLevel(price=Decimal("2848.50"), quantity=1500, orders_count=19),
          OrderBookLevel(price=Decimal("2848.00"), quantity=2000, orders_count=25),
      ]
      _sample_asks = [
          OrderBookLevel(price=Decimal("2850.50"), quantity=350, orders_count=4),
          OrderBookLevel(price=Decimal("2851.00"), quantity=500, orders_count=6),
          OrderBookLevel(price=Decimal("2851.50"), quantity=900, orders_count=11),
          OrderBookLevel(price=Decimal("2852.00"), quantity=1400, orders_count=16),
          OrderBookLevel(price=Decimal("2852.50"), quantity=1800, orders_count=22),
      ]
      _sample_tick = StreamingTickPacket(
          subscription_mode=SUBSCRIPTION_MODE_SNAPQUOTE,
          exchange_type=EXCHANGE_NSE_CM,
          token="2885",  # nosec B106
          sequence_number=1,
          exchange_timestamp_utc=_now_utc,
          last_traded_price=Decimal("2850.25"),
          last_traded_quantity=50,
          average_traded_price=Decimal("2849.80"),
          volume_traded_today=1542000,
          total_buy_quantity=184500,
          total_sell_quantity=176200,
          open_price=Decimal("2840.00"),
          high_price=Decimal("2855.00"),
          low_price=Decimal("2838.00"),
          close_price=Decimal("2845.00"),
          bids=_sample_bids,
          asks=_sample_asks,
      )
      _streaming_handler.books["2885"].update_from_tick(_sample_tick)

    # Meta Strategy Ensemble
    _meta_ensemble = MetaStrategyEnsemble()
    _daily_runner.meta_ensemble = _meta_ensemble
    _daily_runner.streaming_handler = _streaming_handler

    # Recovery, Compliance, Preflight, Options Singletons
    _recovery_mgr = HotStateSnapshotManager(
        snapshot_dir=os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "backups/snapshots",
        )
    )

    from app.compliance.drop_copy import FIXDropCopyFeed
    _drop_copy_feed = FIXDropCopyFeed()

    _preflight_engine = PreFlightReadinessEngine(
        db_path=_cfg.database_url.removeprefix("sqlite:///"),
        database_url=_cfg.database_url,
        session_factory=_SessionLocal,
    )

    _options_resolver = AngelOptionChainResolver()
    if os.environ.get("ALPHATRADE_TESTING") != "1" and hasattr(_options_resolver, "warm_cache_async"):
      _options_resolver.warm_cache_async()
    _options_engine = NiftyOptionsMomentumEngine()
    _daily_runner.options_resolver = _options_resolver
    _daily_runner.options_engine = _options_engine

    from app.compliance.worm_logger import SEBIWORMTradeLogger
    _worm_logger = SEBIWORMTradeLogger()
    _daily_runner.worm_logger = _worm_logger
    _daily_runner.capital_router.worm_logger = _worm_logger
    if _demo_mode:
      if not _worm_logger._chain:
        _worm_logger.append_entry(event_type="ORDER_PLACED", cl_ord_id="DEMO_INIT",
                                 symbol="RELIANCE", side="BUY", quantity=100,
                                 price="2850.00", broker_order_id="DEMO_INIT")
      _drop_copy_feed.publish_execution_report(cl_ord_id="DEMO_INIT", order_id="DEMO_INIT",
                                               exec_type="0", ord_status="0", symbol="RELIANCE",
                                               side="BUY", order_qty=100, price="2850.00")
    _runtime.update({name: value for name, value in locals().items() if name.startswith("_")})

_cfg = _RuntimeRef("_cfg")
_dispatch_journal = _RuntimeRef("_dispatch_journal")
_engine = _RuntimeRef("_engine")
_SessionLocal = _RuntimeRef("_SessionLocal")
_calendar = _RuntimeRef("_calendar")
_LIVE_1K_SYMBOLS = _RuntimeRef("_LIVE_1K_SYMBOLS")
_symbols_for_profile = _RuntimeRef("_symbols_for_profile")
_daily_runner = _RuntimeRef("_daily_runner")
_sor = _RuntimeRef("_sor")
_paper_gw = _RuntimeRef("_paper_gw")
_mock_angel_gw = _RuntimeRef("_mock_angel_gw")
_shadow_reconciler = _RuntimeRef("_shadow_reconciler")
_algo_coordinator = _RuntimeRef("_algo_coordinator")
_demo_mode = _RuntimeRef("_demo_mode")
_streaming_handler = _RuntimeRef("_streaming_handler")
_meta_ensemble = _RuntimeRef("_meta_ensemble")
_recovery_mgr = _RuntimeRef("_recovery_mgr")
_drop_copy_feed = _RuntimeRef("_drop_copy_feed")
_preflight_engine = _RuntimeRef("_preflight_engine")
_options_resolver = _RuntimeRef("_options_resolver")
_options_engine = _RuntimeRef("_options_engine")
_worm_logger = _RuntimeRef("_worm_logger")

# ---------------------------------------------------------------------------
# Helper Methods
# ---------------------------------------------------------------------------
def get_regime_state(symbol: str, lookback_bars: int = 60) -> RegimeState | None:
  with _db_lock:
    with _SessionLocal() as session:
      recs = (
          session.query(MarketCandleRecord)
          .filter(MarketCandleRecord.symbol == symbol, MarketCandleRecord.interval_minutes == 1)
          .order_by(MarketCandleRecord.timestamp_utc.desc())
          .limit(lookback_bars)
          .all()
      )

    if not recs or len(recs) < 20:
      return None

    recs = list(reversed(recs))
    closes = [float(r.close) for r in recs]
    highs = [float(r.high) for r in recs]
    lows = [float(r.low) for r in recs]

    clf = VolatilityRegimeClassifier(min_bars=20)
    clf.fit(closes, highs, lows)
    return clf.predict_current()


def set_runtime_execution_mode(target_mode: str) -> dict[str, Any]:
  """Thread-safe runtime mode switcher between PAPER and LIVE_CASH.

  Enforces strict fail-closed 2FA and preflight checks before enabling LIVE_CASH.
  Keeps F&O strictly isolated in PAPER mode (ALPHATRADE_FNO_PAPER_ONLY=true).
  """
  clean_mode = (target_mode or "").strip().upper()
  if clean_mode not in ("PAPER", "LIVE_CASH"):
    raise HTTPException(
        status_code=400,
        detail=f"Invalid target mode '{target_mode}'. Allowed modes: 'PAPER', 'LIVE_CASH'.",
    )

  with _runtime_lock:
    initialize_runtime()
    now_utc = datetime.now(timezone.utc)

    if clean_mode == "PAPER":
      os.environ["ALPHATRADE_EXECUTION_MODE"] = "PAPER"
      os.environ["ALPHATRADE_FNO_PAPER_ONLY"] = "true"
      _cfg.execution_mode = "PAPER"
      _sor.default_gateway = "PAPER_INTERNAL"
      if getattr(_daily_runner, "live_gateway", None) is not None:
        try:
          _daily_runner.live_gateway.disconnect()
        except Exception as exc:
          logger.debug("Ignoring live_gateway.disconnect() error on mode switch: %s", exc)
        _daily_runner.live_gateway = None
      if _shadow_reconciler is not None and _paper_gw is not None:
        _shadow_reconciler.gateway = _paper_gw
      if hasattr(_daily_runner, "etf_paper_gateway") and hasattr(_daily_runner, "etf_execution_gateway"):
        _daily_runner.etf_execution_gateway = _daily_runner.etf_paper_gateway

      # WORM audit log
      if _worm_logger:
        _worm_logger.append_entry(
            event_type="MODE_SWITCH_PAPER",
            cl_ord_id=f"MODE_SWITCH_{int(now_utc.timestamp())}",
            symbol="SYSTEM",
            side="SWITCH",
            quantity=0,
            price="0.00",
            broker_order_id="PAPER_INTERNAL",
            algo_strategy_id="SYSTEM_OPERATOR",
            order_type="MODE_SWITCH",
            client_code="ALPHATRADE_ADMIN",
        )

      # Webhook alert
      try:
        notifier = WebhookNotificationService()
        notifier.send_alert(
            title="Execution Mode Switched to PAPER",
            message="System execution mode switched to PAPER (paper broker gateway active).",
            severity="INFO",
            details={"mode": "PAPER", "gateway": "PAPER_INTERNAL", "timestamp_utc": now_utc.isoformat()},
        )
      except Exception as exc:
        logger.warning("Notification error on mode switch to PAPER: %s", exc)

      return {
          "execution_mode": "PAPER",
          "fno_paper_only": True,
          "default_gateway": "PAPER_INTERNAL",
          "timestamp_utc": now_utc.isoformat(),
      }

    elif clean_mode == "LIVE_CASH":
      confirmation = os.environ.get("ALPHATRADE_LIVE_CONFIRMATION", "").strip()
      if confirmation != "I_ACCEPT_FINANCIAL_RISK":
        raise HTTPException(
            status_code=403,
            detail=(
                "Fail-closed: Missing ALPHATRADE_LIVE_CONFIRMATION='I_ACCEPT_FINANCIAL_RISK' "
                "in server environment. Cannot authorize live cash execution."
            ),
        )

      # Verify live gateway exists and connects cleanly
      gw = _daily_runner.live_gateway
      if gw is None:
        try:
          from app.execution.gateway import LiveAngelSmartAPIGateway
          gw = LiveAngelSmartAPIGateway()
          _daily_runner.live_gateway = gw
        except Exception as exc:
          raise HTTPException(
              status_code=503,
              detail=f"LiveAngelSmartAPIGateway initialization failed: {exc}",
          ) from exc

      if not getattr(gw, "connected", False):
        try:
          gw.connect()
        except Exception as exc:
          raise HTTPException(
              status_code=503,
              detail=f"Live broker authentication failed: {exc}",
          ) from exc

      # Check pre-flight readiness engine
      if _preflight_engine:
        report = _preflight_engine.execute_full_audit()
        if report.overall_decision == "NO_GO":
          critical_fails = [c.name for c in report.checks if c.status == GateStatus.FAILED and c.critical]
          raise HTTPException(
              status_code=403,
              detail=f"Pre-flight readiness checks failed ({', '.join(critical_fails) if critical_fails else 'NO_GO'}). Cannot switch to LIVE_CASH.",
          )

      os.environ["ALPHATRADE_EXECUTION_MODE"] = "LIVE"
      os.environ["ALPHATRADE_FNO_PAPER_ONLY"] = "true"
      _cfg.execution_mode = "LIVE"

      if gw.name not in _sor.gateways:
        _sor.register_gateway(gw)
      _sor.default_gateway = gw.name
      if hasattr(_daily_runner, "etf_execution_gateway"):
        _daily_runner.etf_execution_gateway = gw

      # WORM audit log
      if _worm_logger:
        _worm_logger.append_entry(
            event_type="MODE_SWITCH_LIVE_CASH",
            cl_ord_id=f"MODE_SWITCH_{int(now_utc.timestamp())}",
            symbol="SYSTEM",
            side="SWITCH",
            quantity=0,
            price="0.00",
            broker_order_id=gw.name,
            algo_strategy_id="SYSTEM_OPERATOR",
            order_type="MODE_SWITCH",
            client_code="ALPHATRADE_ADMIN",
        )

      # Webhook alert
      try:
        notifier = WebhookNotificationService()
        notifier.send_alert(
            title="⚠️ Execution Mode Switched to LIVE CASH",
            message="System execution mode switched to LIVE CASH. Real-money NSE Cash Equity/ETF execution active via Angel One SmartAPI. F&O remains PAPER-only.",
            severity="WARNING",
            details={"mode": "LIVE_CASH", "gateway": gw.name, "timestamp_utc": now_utc.isoformat()},
        )
      except Exception as exc:
        logger.warning("Notification error on mode switch to LIVE_CASH: %s", exc)

      return {
          "execution_mode": "LIVE",
          "fno_paper_only": True,
          "default_gateway": gw.name,
          "timestamp_utc": now_utc.isoformat(),
      }


# ---------------------------------------------------------------------------
# Lifespan Hooks
# ---------------------------------------------------------------------------
def startup_lifespan() -> None:
  """Executes on FastAPI application startup."""
  logger.info("AlphaTrade AI v2.0 Lifespan Startup: Starting daily runner and registering gateways.")
  initialize_runtime()
  if _daily_runner.live_gateway and not _daily_runner.live_gateway.connected:
    try:
      _daily_runner.live_gateway.connect()
      logger.info("LiveAngelSmartAPIGateway successfully connected on startup.")
    except Exception as exc:
      logger.warning("Live gateway connection deferred: %s", exc)
  if not _daily_runner.is_running:
    _daily_runner.start()


def shutdown_lifespan() -> None:
  """Executes on FastAPI application shutdown."""
  logger.info("AlphaTrade AI v2.0 Lifespan Shutdown: Stopping daily runner.")
  with _runtime_lock:
    if not _runtime:
      return
    try:
      if _daily_runner.is_running:
        _daily_runner.stop(wait=True)
      if _daily_runner.live_gateway:
        _daily_runner.live_gateway.close()
      provider_close = getattr(_daily_runner.provider, "close", None)
      if provider_close is not None:
        provider_close()
      _daily_runner._engine.close()
      _dispatch_journal.close()
      _engine.close()
    finally:
      _runtime.clear()
