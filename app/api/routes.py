"""Aggregated API router and backwards-compatible re-exports for AlphaTrade AI v2.0."""

from fastapi import APIRouter, Depends

# Domain Routers
from app.api.market import router as market_router
from app.api.orders import router as orders_router
from app.api.risk import router as risk_router
from app.api.fno import router as fno_router
from app.api.research import router as research_router
from app.api.system import router as system_router

# Core singletons, dependencies, and models re-exported for tests and backward compatibility
from app.api.deps import (
    _cfg,
    _engine,
    _SessionLocal,
    _calendar,
    _LIVE_1K_SYMBOLS,
    _symbols_for_profile,
    _daily_runner,
    _sor,
    _paper_gw,
    _mock_angel_gw,
    _shadow_reconciler,
    _algo_coordinator,
    _demo_mode,
    _streaming_handler,
    _meta_ensemble,
    _recovery_mgr,
    _drop_copy_feed,
    _preflight_engine,
    _options_resolver,
    _options_engine,
    _db_lock,
    get_regime_state,
    require_api_key,
    startup_lifespan,
    shutdown_lifespan,
    is_live_mode_authorized,
    to_decimal,
    round_paise,
    to_ist,
    NSECalendar,
    load_app_config,
    init_db,
    PaperBroker,
    PaperBrokerGateway,
    MockAngelSmartAPIGateway,
    LiveAngelSmartAPIGateway,
    SmartOrderRouter,
    RealTimeShadowReconciler,
    AlgoExecutionCoordinator,
    ParentOrderRequest,
    TWAPExecutionEngine,
    DynamicVWAPExecutionEngine,
    ExecutionAnalyticsEngine,
    ExecutionSliceFill,
    compute_implementation_shortfall,
    MicrostructureLiquidityGate,
    OrderBookDepth,
    OrderBookLevel,
    analyze_order_book,
    MarketRegime,
    RegimeState,
    VolatilityRegimeClassifier,
    MetaStrategyEnsemble,
    PortfolioLedger,
    compute_trade_analytics,
    generate_trade_journal_csv,
    generate_daily_report,
    list_backtest_summaries,
    run_augmented_factor_ablation_from_db,
    run_monte_carlo_resampling,
    run_hyperparameter_optimization,
    RiskParityAllocator,
    RiskEngine,
    IntradayMarginStressEngine,
    PortfolioVaREngine,
    ScheduledDailyRunner,
    PreFlightReadinessEngine,
    HotStateSnapshotManager,
    AngelOptionChainResolver,
    NiftyOptionsMomentumEngine,
    BrokerOrderRequest,
    OrderRecord,
    PositionRecord,
    TradeSignalRecord,
    PortfolioSnapshotRecord,
    BacktestTradeRecord,
    DataQualityEventRecord,
    CandleBar,
    StreamingFeedHandler,
    StreamingTickPacket,
    BinaryPacketParser,
    SUBSCRIPTION_MODE_SNAPQUOTE,
    EXCHANGE_NSE_CM,
)

# Alias for private symbol backward compatibility
_require_api_key = require_api_key

# Unified API router assembling domain routers
router = APIRouter()
router.include_router(market_router)
router.include_router(orders_router, dependencies=[Depends(require_api_key)])
router.include_router(risk_router, dependencies=[Depends(require_api_key)])
router.include_router(fno_router, dependencies=[Depends(require_api_key)])
router.include_router(research_router, dependencies=[Depends(require_api_key)])
router.include_router(system_router)
