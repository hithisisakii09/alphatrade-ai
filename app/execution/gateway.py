"""Multi-Broker Execution Gateway & Smart Order Router (SOR) Abstraction (Milestone M24 + Live Angel One Gateway).

Conforms strictly to institutional execution architecture:
1. Protocol-agnostic abstract BrokerGateway interface (Order placement, cancellation, positions, margins).
2. Pure Decimal financial arithmetic with zero binary float drift.
3. Strict fail-closed paper mode enforcement (assert_paper_mode()).
4. Multi-factor safety authorization for live execution (assert_live_mode_authorized()).
5. Concrete PaperBrokerGateway adapter integrating internal PaperBroker and PortfolioLedger.
6. Concrete MockAngelSmartAPIGateway simulating external OpenAPI broker trade streams.
7. Concrete LiveAngelSmartAPIGateway communicating with Angel One SmartAPI endpoints.
8. Multi-venue SmartOrderRouter (SOR) selecting optimal execution paths.
"""

from abc import ABC, abstractmethod
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import logging
import os
import time
from typing import Any
import uuid
import httpx

from app.execution.order_journal import OrderDispatchJournal
from app.core.config import get_order_journal_path
from app.core.clock import to_ist
from app.core.execution_guard import assert_live_mode_authorized, assert_safe_execution_mode
from app.core.money import round_paise, round_price, to_decimal
from app.data.providers import ANGEL_SYMBOL_TOKENS, _RateLimiter, generate_totp

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class BrokerOrderRequest:
  """Standardized outbound order request."""
  symbol: str
  side: str  # "BUY" or "SELL"
  quantity: int
  order_type: str = "MARKET"  # "MARKET", "LIMIT", "SL-M"
  price: Decimal | None = None
  trigger_price: Decimal | None = None
  idempotency_key: str = field(default_factory=lambda: f"IDEMP_{uuid.uuid4().hex[:12]}")
  product_type: str = "MIS"  # Cash Intraday MIS or NFO INTRADAY
  tag: str | None = None
  exchange: str = "NSE"  # "NSE" or "NFO"
  symbol_token: str | None = None


@dataclass(frozen=True)
class BrokerOrderResponse:
  """Standardized broker order placement / lifecycle response."""
  broker_order_id: str
  client_order_id: str
  symbol: str
  side: str
  quantity: int
  filled_quantity: int
  average_price: Decimal
  status: str  # "SUBMITTED", "ACCEPTED", "REJECTED", "FILLED", "CANCELLED"
  rejection_reason: str | None
  timestamp_utc: datetime


@dataclass(frozen=True)
class BrokerPosition:
  """Position record reported by broker."""
  symbol: str
  quantity: int
  average_price: Decimal
  current_price: Decimal
  unrealized_pnl: Decimal
  product: str = "MIS"


@dataclass(frozen=True)
class BrokerMarginInfo:
  """Account margin utilization reported by broker."""
  available_cash: Decimal
  used_margin: Decimal
  total_equity: Decimal
  collateral: Decimal = Decimal("0.00")


@dataclass(frozen=True)
class GatewayConnectionStatus:
  """Health and protocol connection status of a broker gateway."""
  gateway_name: str
  protocol: str  # "IN_PROCESS", "REST", "FIX"
  connected: bool
  latency_ms: float
  last_heartbeat_utc: datetime


class BrokerGateway(ABC):
  """Abstract Protocol-Agnostic Broker Execution Gateway."""

  def __init__(self, name: str):
    if "LIVE" in name.upper():
      assert_live_mode_authorized()
    else:
      assert_safe_execution_mode()
    self.name = name

  @abstractmethod
  def connect(self) -> bool:
    """Establishes connection / session with broker."""
    pass

  @abstractmethod
  def disconnect(self) -> None:
    """Terminates session."""
    pass

  @abstractmethod
  def is_connected(self) -> bool:
    """Returns True if gateway is active and authenticated."""
    pass

  @property
  def connected(self) -> bool:
    return self.is_connected()

  @abstractmethod
  def get_status(self) -> GatewayConnectionStatus:
    """Returns connection diagnostics and latency."""
    pass

  @abstractmethod
  def place_order(self, request: BrokerOrderRequest) -> BrokerOrderResponse:
    """Places an order with the broker."""
    pass

  @abstractmethod
  def cancel_order(self, broker_order_id: str) -> bool:
    """Cancels an open order."""
    pass

  @abstractmethod
  def get_order_status(self, broker_order_id: str) -> BrokerOrderResponse | None:
    """Fetches order lifecycle state."""
    pass

  @abstractmethod
  def get_positions(self) -> list[BrokerPosition]:
    """Fetches open position book from broker."""
    pass

  @abstractmethod
  def get_margins(self) -> BrokerMarginInfo:
    """Fetches real-time margin ledger from broker."""
    pass

  def get_nifty_spot_quote(self) -> Decimal:
    """Default spot quote provider for paper/mock gateways."""
    return Decimal("24350.00")

  def find_budget_option(
      self,
      resolver: Any,
      available_cash: Decimal,
      spot: Decimal,
      target_price: Decimal | None = None,
      option_type: str = "CE",
  ) -> tuple[Any, Decimal]:
    """Default budget option resolution for gateways."""
    step = Decimal("50")
    spot_dec = to_decimal(spot)
    atm = round(spot_dec / step) * step
    offset = 2 if (target_price and target_price < Decimal("10.00")) else 1
    contract = resolver.resolve_strike("NIFTY", option_type, spot_dec, offset_strikes=offset)
    if not contract:
      expiry = resolver.get_nearest_expiry("NIFTY") or "23NOV2026"
      target_strike = atm + (offset * step) if option_type == "CE" else atm - (offset * step)
      from app.data.option_chain import OptionContract
      contract = OptionContract(
          symbol=f"NIFTY{expiry}{int(target_strike)}{option_type}",
          token=str(64413),
          name="NIFTY",
          strike=target_strike,
          option_type=option_type,
          expiry=expiry,
          lotsize=65,
          tick_size=Decimal("0.05"),
          exchange="NFO",
      )
    ltp = target_price or Decimal("6.50")
    return contract, ltp


class PaperBrokerGateway(BrokerGateway):
  """Adapter connecting the internal PaperBroker and PortfolioLedger to BrokerGateway."""

  def __init__(self, paper_broker: Any = None, ledger: Any = None, name: str = "PAPER_INTERNAL"):
    super().__init__(name=name)
    self.paper_broker = paper_broker
    self.ledger = ledger
    self._connected = True
    self._orders: dict[str, BrokerOrderResponse] = {}
    self._idempotency_cache: dict[str, BrokerOrderResponse] = {}

  def connect(self) -> bool:
    assert_safe_execution_mode()
    self._connected = True
    return True

  def disconnect(self) -> None:
    self._connected = False

  def is_connected(self) -> bool:
    return self._connected

  def get_status(self) -> GatewayConnectionStatus:
    return GatewayConnectionStatus(
        gateway_name=self.name,
        protocol="IN_PROCESS",
        connected=self._connected,
        latency_ms=0.25,
        last_heartbeat_utc=datetime.now(timezone.utc),
    )

  def place_order(self, request: BrokerOrderRequest) -> BrokerOrderResponse:
    assert_safe_execution_mode()
    if request.idempotency_key in self._idempotency_cache:
      return self._idempotency_cache[request.idempotency_key]
    now = datetime.now(timezone.utc)
    broker_id = f"PB_ORD_{uuid.uuid4().hex[:10]}"

    if request.quantity <= 0 or request.price is None or not request.price.is_finite() or request.price <= 0:
      resp = BrokerOrderResponse(
          broker_order_id=broker_id,
          client_order_id=request.idempotency_key,
          symbol=request.symbol,
          side=request.side,
          quantity=request.quantity,
          filled_quantity=0,
          average_price=Decimal("0.00"),
          status="REJECTED",
          rejection_reason="QUANTITY_MUST_BE_POSITIVE" if request.quantity <= 0 else "VALID_REFERENCE_PRICE_REQUIRED",
          timestamp_utc=now,
      )
      self._orders[broker_id] = resp
      self._idempotency_cache[request.idempotency_key] = resp
      return resp

    fill_price = request.price
    resp = BrokerOrderResponse(
        broker_order_id=broker_id,
        client_order_id=request.idempotency_key,
        symbol=request.symbol,
        side=request.side,
        quantity=request.quantity,
        filled_quantity=request.quantity,
        average_price=fill_price,
        status="FILLED",
        rejection_reason=None,
        timestamp_utc=now,
    )
    self._orders[broker_id] = resp
    self._idempotency_cache[request.idempotency_key] = resp
    return resp

  def cancel_order(self, broker_order_id: str) -> bool:
    if broker_order_id in self._orders:
      ord_resp = self._orders[broker_order_id]
      if ord_resp.status in ("SUBMITTED", "ACCEPTED"):
        self._orders[broker_order_id] = BrokerOrderResponse(
            broker_order_id=ord_resp.broker_order_id,
            client_order_id=ord_resp.client_order_id,
            symbol=ord_resp.symbol,
            side=ord_resp.side,
            quantity=ord_resp.quantity,
            filled_quantity=0,
            average_price=Decimal("0.00"),
            status="CANCELLED",
            rejection_reason="CANCELLED_BY_USER",
            timestamp_utc=datetime.now(timezone.utc),
        )
        return True
    return False

  def get_order_status(self, broker_order_id: str) -> BrokerOrderResponse | None:
    return self._orders.get(broker_order_id)

  def get_positions(self) -> list[BrokerPosition]:
    if self.ledger is None:
      return []
    res: list[BrokerPosition] = []
    open_positions = self.ledger.get_open_positions() if hasattr(self.ledger, "get_open_positions") else []
    pos_iter = open_positions.values() if isinstance(open_positions, dict) else open_positions
    for pos in pos_iter:
      sym = getattr(pos, "symbol", "")
      qty = getattr(pos, "quantity", 0)
      avg_p = getattr(pos, "entry_price", Decimal("0.00"))
      curr_p = getattr(pos, "current_price", avg_p)
      pnl = getattr(pos, "unrealized_pnl", getattr(pos, "unrealized_pnl_inr", Decimal("0.00")))
      res.append(
          BrokerPosition(
              symbol=sym,
              quantity=qty,
              average_price=to_decimal(avg_p),
              current_price=to_decimal(curr_p),
              unrealized_pnl=to_decimal(pnl),
              product="MIS",
          )
      )
    return res

  def get_margins(self) -> BrokerMarginInfo:
    if self.ledger is None:
      return BrokerMarginInfo(
          available_cash=Decimal("100000.00"),
          used_margin=Decimal("0.00"),
          total_equity=Decimal("100000.00"),
      )
    cash = self.ledger.get_cash_balance()
    deployed = self.ledger.get_deployed_exposure()
    unrealized = self.ledger.get_daily_unrealized_pnl()
    total = cash + deployed + unrealized
    used_margin = round_paise(deployed * Decimal("0.20"))
    return BrokerMarginInfo(
        available_cash=cash,
        used_margin=used_margin,
        total_equity=total,
    )


class MockAngelSmartAPIGateway(BrokerGateway):
  """Simulated Angel One SmartAPI Protocol Gateway for multi-venue testing."""

  def __init__(self, name: str = "ANGEL_SMARTAPI_MOCK"):
    super().__init__(name=name)
    self._connected = True
    self._orders: dict[str, BrokerOrderResponse] = {}
    self._idempotency_cache: dict[str, BrokerOrderResponse] = {}
    self._positions: dict[str, BrokerPosition] = {}
    self._cash: Decimal = Decimal("100000.00")
    self._used_margin: Decimal = Decimal("0.00")

  def connect(self) -> bool:
    assert_safe_execution_mode()
    self._connected = True
    return True

  def disconnect(self) -> None:
    self._connected = False

  def is_connected(self) -> bool:
    return self._connected

  def get_status(self) -> GatewayConnectionStatus:
    return GatewayConnectionStatus(
        gateway_name=self.name,
        protocol="REST",
        connected=self._connected,
        latency_ms=12.50,
        last_heartbeat_utc=datetime.now(timezone.utc),
    )

  def place_order(self, request: BrokerOrderRequest) -> BrokerOrderResponse:
    assert_safe_execution_mode()
    now = datetime.now(timezone.utc)
    broker_id = f"ANGEL_{uuid.uuid4().hex[:10]}"

    if request.quantity <= 0 or request.price is None or not request.price.is_finite() or request.price <= 0:
      resp = BrokerOrderResponse(
          broker_order_id=broker_id,
          client_order_id=request.idempotency_key,
          symbol=request.symbol,
          side=request.side,
          quantity=request.quantity,
          filled_quantity=0,
          average_price=Decimal("0.00"),
          status="REJECTED",
          rejection_reason="QUANTITY_MUST_BE_POSITIVE" if request.quantity <= 0 else "VALID_REFERENCE_PRICE_REQUIRED",
          timestamp_utc=now,
      )
      self._orders[broker_id] = resp
      return resp

    fill_price = request.price
    resp = BrokerOrderResponse(
        broker_order_id=broker_id,
        client_order_id=request.idempotency_key,
        symbol=request.symbol,
        side=request.side,
        quantity=request.quantity,
        filled_quantity=request.quantity,
        average_price=fill_price,
        status="FILLED",
        rejection_reason=None,
        timestamp_utc=now,
    )
    self._orders[broker_id] = resp

    if request.side.upper() == "BUY":
      existing = self._positions.get(request.symbol)
      if existing:
        new_qty = existing.quantity + request.quantity
        new_avg = round_price((existing.average_price * existing.quantity + fill_price * request.quantity) / Decimal(new_qty))
        self._positions[request.symbol] = BrokerPosition(
            symbol=request.symbol,
            quantity=new_qty,
            average_price=new_avg,
            current_price=fill_price,
            unrealized_pnl=Decimal("0.00"),
        )
      else:
        self._positions[request.symbol] = BrokerPosition(
            symbol=request.symbol,
            quantity=request.quantity,
            average_price=fill_price,
            current_price=fill_price,
            unrealized_pnl=Decimal("0.00"),
        )
      margin_needed = round_paise(Decimal(request.quantity) * fill_price * Decimal("0.20"))
      self._used_margin += margin_needed
      self._cash = max(Decimal("0.00"), self._cash - margin_needed)

    return resp

  def cancel_order(self, broker_order_id: str) -> bool:
    if broker_order_id in self._orders:
      ord_resp = self._orders[broker_order_id]
      if ord_resp.status in ("SUBMITTED", "ACCEPTED"):
        self._orders[broker_order_id] = BrokerOrderResponse(
            broker_order_id=ord_resp.broker_order_id,
            client_order_id=ord_resp.client_order_id,
            symbol=ord_resp.symbol,
            side=ord_resp.side,
            quantity=ord_resp.quantity,
            filled_quantity=0,
            average_price=Decimal("0.00"),
            status="CANCELLED",
            rejection_reason="CANCELLED_BY_BROKER",
            timestamp_utc=datetime.now(timezone.utc),
        )
        return True
    return False

  def get_order_status(self, broker_order_id: str) -> BrokerOrderResponse | None:
    return self._orders.get(broker_order_id)

  def get_positions(self) -> list[BrokerPosition]:
    return list(self._positions.values())

  def get_margins(self) -> BrokerMarginInfo:
    return BrokerMarginInfo(
        available_cash=self._cash,
        used_margin=self._used_margin,
        total_equity=self._cash + self._used_margin,
    )

  def inject_mock_position(self, pos: BrokerPosition) -> None:
    self._positions[pos.symbol] = pos

  def clear_mock_positions(self) -> None:
    self._positions.clear()
    self._used_margin = Decimal("0.00")


class LiveAngelSmartAPIGateway(BrokerGateway):
  """Live Production Execution Gateway for Angel One SmartAPI (Order Routing & RMS Ledger).

  Requires explicit two-factor authorization:
  - ALPHATRADE_EXECUTION_MODE='LIVE' or 'LIVE_SANDBOX'
  - ALPHATRADE_LIVE_CONFIRMATION='I_ACCEPT_FINANCIAL_RISK'
  """

  BASE_URL = "https://apiconnect.angelone.in"
  LOGIN_URL = "https://apiconnect.angelone.in/rest/auth/angelbroking/user/v1/loginByPassword"
  PLACE_ORDER_URL = "https://apiconnect.angelone.in/rest/secure/angelbroking/order/v1/placeOrder"
  CANCEL_ORDER_URL = "https://apiconnect.angelone.in/rest/secure/angelbroking/order/v1/cancelOrder"
  ORDER_BOOK_URL = "https://apiconnect.angelone.in/rest/secure/angelbroking/order/v1/getOrderBook"
  POSITIONS_URL = "https://apiconnect.angelone.in/rest/secure/angelbroking/portfolio/v1/getPosition"
  RMS_URL = "https://apiconnect.angelone.in/rest/secure/angelbroking/user/v1/getRMS"

  def __init__(
      self,
      api_key: str | None = None,
      client_code: str | None = None,
      totp_secret: str | None = None,
      password: str | None = None,
      jwt_token: str | None = None,
      name: str = "ANGEL_LIVE",
      max_order_quantity: int | None = None,
      http_client: httpx.Client | None = None,
      order_journal_path: str | None = None,
  ):
    super().__init__(name=name)
    self.api_key = api_key or os.environ.get("ANGEL_API_KEY")
    self.client_code = client_code or os.environ.get("ANGEL_CLIENT_CODE")
    self.totp_secret = totp_secret or os.environ.get("ANGEL_TOTP_SECRET")
    self.password = password or os.environ.get("ANGEL_PASSWORD")
    self.jwt_token = jwt_token or os.environ.get("ANGEL_JWT_TOKEN")
    self.feed_token: str | None = None
    self.refresh_token: str | None = None
    self.max_order_quantity = max_order_quantity or int(os.environ.get("ALPHATRADE_LIVE_MAX_QUANTITY", "100"))
    self.fno_paper_mode_only = os.environ.get("ALPHATRADE_FNO_PAPER_ONLY", "true").lower() in ("true", "1", "yes")
    self._paper_fno_orders: dict[str, BrokerOrderResponse] = {}
    self._rate_limiter = _RateLimiter(min_interval_sec=0.35)
    self._client = http_client or httpx.Client(timeout=15.0)
    self._connected = False
    self._idempotency_cache: dict[str, tuple[float, BrokerOrderResponse]] = {}
    self._idempotency_ttl_sec: float = 300.0
    self._journal_path = order_journal_path or get_order_journal_path()
    self._journal = None
    self.cache_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        ".cache",
    )
    if not self.jwt_token:
      self._load_cached_session()
    if self.jwt_token:
      self._connected = True

  def _get_client(self) -> httpx.Client:
    if not hasattr(self, "_client") or self._client is None or self._client.is_closed:
      self._client = httpx.Client(timeout=15.0)
    return self._client

  def close(self) -> None:
    if getattr(self, "_journal", None) is not None:
      self._journal.close()
      self._journal = None
    if hasattr(self, "_client") and self._client and not self._client.is_closed:
      self._client.close()

  def __del__(self) -> None:
    self.close()

  def _load_cached_session(self) -> None:
    session_file = os.path.join(self.cache_dir, "angel_session.json")
    if os.path.exists(session_file):
      try:
        with open(session_file, "r") as f:
          data = json.load(f)
        today_ist = to_ist(datetime.now(timezone.utc)).strftime("%Y-%m-%d")
        if data.get("session_date") == today_ist and data.get("client_code") == self.client_code:
          self.jwt_token = data.get("jwt_token")
          self.feed_token = data.get("feed_token")
          self.refresh_token = data.get("refresh_token")
          if self.jwt_token:
            self._connected = True
      except Exception as exc:
        logger.debug("Ignoring cached Angel One session load failure: %s", exc)

  def _save_cached_session(self) -> None:
    """Persist session tokens to disk only when ALPHATRADE_PERSIST_SESSION=true.

    Tokens are kept in memory by default (safer). If disk caching is enabled,
    file is written with 0o600 permissions and errors are properly logged.
    """
    persist = os.environ.get("ALPHATRADE_PERSIST_SESSION", "false").lower() in ("true", "1", "yes")
    if not persist:
      return  # Keep tokens in memory only (safe default)
    try:
      os.makedirs(self.cache_dir, exist_ok=True)
      session_file = os.path.join(self.cache_dir, "angel_session.json")
      today_ist = to_ist(datetime.now(timezone.utc)).strftime("%Y-%m-%d")
      payload = {
          "session_date": today_ist,
          "client_code": self.client_code,
          "jwt_token": self.jwt_token,
          "feed_token": self.feed_token,
          "refresh_token": self.refresh_token,
          "saved_at_utc": datetime.now(timezone.utc).isoformat(),
      }
      with open(session_file, "w") as f:
        json.dump(payload, f, indent=2)
      # Restrict file to owner read/write only
      os.chmod(session_file, 0o600)
      logger.info("Angel One session cached to disk at %s (0600 permissions).", session_file)
    except Exception as exc:
      logger.error("Failed to persist Angel One session cache: %s", exc)

  def _get_public_ip(self) -> str:
    ip = os.environ.get("ANGEL_CLIENT_PUBLIC_IP")
    if ip and ip not in ("127.0.0.1", "192.0.2.1"):
      return ip
    try:
      with httpx.Client(timeout=3.0) as cl:
        resolved = cl.get("https://api.ipify.org").text.strip()
        if resolved:
          os.environ["ANGEL_CLIENT_PUBLIC_IP"] = resolved
          return resolved
    except Exception as exc:
      logger.debug("Failed to resolve public IP from ipify: %s", exc)
    return "49.37.155.213"

  def _get_auth_headers(self) -> dict[str, str]:
    if not self.jwt_token:
      raise RuntimeError("Angel One session token missing. Must call connect() first.")
    public_ip = self._get_public_ip()
    mac_addr = os.environ.get("ANGEL_MAC_ADDRESS", "02:00:00:00:00:00")
    return {
        "Authorization": f"Bearer {self.jwt_token}",
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-UserType": "USER",
        "X-SourceID": "WEB",
        "X-ClientLocalIP": "127.0.0.1",
        "X-ClientPublicIP": public_ip,
        "X-MACAddress": mac_addr,
        "X-PrivateKey": self.api_key or "",
    }

  def connect(self) -> bool:
    assert_live_mode_authorized()
    if self.jwt_token and self._connected:
      return True
    if not self.client_code or not self.api_key or not self.totp_secret or not self.password:
      raise RuntimeError("Incomplete Angel One live broker credentials in environment.")

    totp = generate_totp(self.totp_secret)
    payload = {
        "clientcode": self.client_code,
        "password": self.password,
        "totp": totp,
    }
    public_ip = self._get_public_ip()
    mac_addr = os.environ.get("ANGEL_MAC_ADDRESS", "02:00:00:00:00:00")
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-UserType": "USER",
        "X-SourceID": "WEB",
        "X-ClientLocalIP": "127.0.0.1",
        "X-ClientPublicIP": public_ip,
        "X-MACAddress": mac_addr,
        "X-PrivateKey": self.api_key,
    }
    self._rate_limiter.wait()
    client = self._get_client()
    resp = client.post(self.LOGIN_URL, json=payload, headers=headers)
    resp.raise_for_status()
    data = resp.json()
    if not data.get("status"):
      raise RuntimeError(f"Angel One login failed: {data.get('message', 'Auth rejection')}")
    toks = data.get("data", {})
    self.jwt_token = toks.get("jwtToken")
    self.feed_token = toks.get("feedToken")
    self.refresh_token = toks.get("refreshToken")
    self._connected = True
    self._save_cached_session()
    return True

  def disconnect(self) -> None:
    self._connected = False
    self.jwt_token = None
    self.close()

  def is_connected(self) -> bool:
    return self._connected and bool(self.jwt_token)

  def get_status(self) -> GatewayConnectionStatus:
    start_t = time.perf_counter()
    connected = self.is_connected()
    latency_ms = (time.perf_counter() - start_t) * 1000.0
    return GatewayConnectionStatus(
        gateway_name=self.name,
        protocol="REST",
        connected=connected,
        latency_ms=max(1.0, round(latency_ms, 2)),
        last_heartbeat_utc=datetime.now(timezone.utc),
    )

  def _resolve_is_nfo(self, request: BrokerOrderRequest) -> bool:
    if request.exchange and request.exchange.upper() == "NFO":
      return True
    sym = request.symbol.strip().upper()
    try:
      from app.data.option_chain import AngelOptionChainResolver
      resolver = AngelOptionChainResolver()
      if resolver.get_contract_by_symbol(sym):
        return True
    except Exception as exc:
      logger.debug("Failed to resolve NFO contract for symbol %s: %s", sym, exc)
    if sym.startswith("NIFTY") and (sym.endswith("CE") or sym.endswith("PE") or "FUT" in sym):
      return True
    return False

  _INTERNAL_TO_BROKER_SYMBOL = {
      "TATAMOTORS": "TMPV",
  }
  _BROKER_TO_INTERNAL_SYMBOL = {v: k for k, v in _INTERNAL_TO_BROKER_SYMBOL.items()}

  def _resolve_tradingsymbol(self, symbol: str, is_nfo: bool) -> str:
    sym = symbol.strip().upper()
    if is_nfo:
      return sym
    base = sym[:-3] if sym.endswith("-EQ") else sym
    mapped = self._INTERNAL_TO_BROKER_SYMBOL.get(base, base)
    return f"{mapped}-EQ"

  def _normalize_broker_symbol(self, tradingsymbol: str) -> str:
    sym = (tradingsymbol or "").strip().upper()
    if sym.endswith("-EQ"):
      sym = sym[:-3]
    return self._BROKER_TO_INTERNAL_SYMBOL.get(sym, sym)

  def _read_get(self, url: str):
    for attempt in range(4):
      self._rate_limiter.wait()
      response = self._get_client().get(url, headers=self._get_auth_headers())
      if response.status_code != 429 and response.status_code < 500:
        response.raise_for_status()
        return response
      if attempt < 3:
        time.sleep(0.2 * (2 ** attempt))
    response.raise_for_status()
    return response

  @staticmethod
  def _map_orderbook_status(raw_status: str, qty: int, filled: int) -> str:
    low = (raw_status or "").strip().lower()
    if low in ("complete", "filled"):
      return "FILLED"
    if low in ("rejected", "cancelled"):
      return low.upper()
    if low in ("partially filled", "partial", "partially_filled") or (0 < filled < qty):
      return "PARTIALLY_FILLED"
    return "ACCEPTED"

  def _reconcile_order_from_orderbook(
      self,
      client_order_id: str,
      tag: str | None = None,
      symbol: str | None = None,
      side: str | None = None,
      quantity: int | None = None,
  ) -> BrokerOrderResponse | None:
    """Queries orderbook to find if an order with matching ordertag + transactiontype + quantity was placed."""
    try:
      if not self.is_connected():
        self.connect()
      self._rate_limiter.wait()
      resp = self._read_get(self.ORDER_BOOK_URL)
      if resp.status_code != 200 or not resp.text.strip():
        return None
      data = resp.json()
      orders_list = data.get("data") or []
      if not isinstance(orders_list, list):
        return None

      for item in orders_list:
        item_tag = str(item.get("ordertag") or "")
        item_sym = self._normalize_broker_symbol(item.get("tradingsymbol") or "")
        item_side = str(item.get("transactiontype") or "").strip().upper()
        item_qty = int(item.get("quantity") or 0)

        match_tag = bool(tag and item_tag == tag)
        match_sym = bool(symbol and item_sym == self._normalize_broker_symbol(symbol))
        match_side = side is None or not item_side or item_side == side.strip().upper()
        match_qty = quantity is None or item_qty == 0 or item_qty == quantity

        if (match_tag and match_side and match_qty) or (not tag and match_sym and match_side and match_qty):
          filled = int(item.get("filledshares") or 0)
          stat = self._map_orderbook_status(item.get("status") or "", item_qty, filled)

          return BrokerOrderResponse(
              broker_order_id=str(item.get("orderid", "")),
              client_order_id=client_order_id,
              symbol=item_sym,
              side=item_side or "BUY",
              quantity=item_qty,
              filled_quantity=filled,
              average_price=to_decimal(str(item.get("averageprice") if item.get("averageprice") is not None else "0")),
              status=stat,
              rejection_reason=item.get("text"),
              timestamp_utc=datetime.now(timezone.utc),
          )
    except Exception as exc:
      logger.warning("Error querying order book during reconciliation: %s", exc)
    return None

  def _unknown_order(self, request, reason):
    return BrokerOrderResponse(
        broker_order_id="", client_order_id=request.idempotency_key,
        symbol=request.symbol, side=request.side, quantity=request.quantity,
        filled_quantity=0, average_price=Decimal("0"), status="UNKNOWN",
        rejection_reason=reason, timestamp_utc=datetime.now(timezone.utc),
    )

  def place_order(self, request: BrokerOrderRequest) -> BrokerOrderResponse:
    assert_live_mode_authorized()
    if not request.idempotency_key:
      raise ValueError("An idempotency key is required")
    if self._journal is None:
      self._journal = OrderDispatchJournal(self._journal_path)
    account = self.client_code or "UNCONFIGURED"
    fingerprint = hashlib.sha256(json.dumps(asdict(request), sort_keys=True, default=str).encode()).hexdigest()
    tag = "AT" + hashlib.sha256((account + ":" + request.idempotency_key).encode()).hexdigest()[:18]
    fresh, payload = self._journal.reserve(account, request.idempotency_key, fingerprint, tag)
    tagged_request = replace(request, tag=tag)
    if not fresh:
      if payload and payload["status"] != "UNKNOWN":
        return self._journal.restore(payload, BrokerOrderResponse)
      reconciled = self._reconcile_order_from_orderbook(request.idempotency_key, tag, request.symbol)
      if reconciled:
        self._journal.record(account, request.idempotency_key, reconciled)
        return reconciled
      return self._unknown_order(request, "Dispatch is unresolved; automatic redispatch is prohibited")
    try:
      response = self._place_order_once(tagged_request)
    except Exception:
      # Reservation survives process failure or any ambiguous transport outcome.
      logger.exception("Order dispatch interrupted; reservation retained")
      response = self._unknown_order(request, "Dispatch interrupted; reconciliation required")
    self._journal.record(account, request.idempotency_key, response)
    return response

  def _place_order_once(self, request: BrokerOrderRequest) -> BrokerOrderResponse:
    assert_live_mode_authorized()
    now = datetime.now(timezone.utc)

    # 0. Idempotency Check
    if request.idempotency_key in self._idempotency_cache:
      cached_time, cached_resp = self._idempotency_cache[request.idempotency_key]
      if time.time() - cached_time < self._idempotency_ttl_sec:
        logger.info("Returning cached order response for idempotency_key=%s", request.idempotency_key)
        return cached_resp

    if request.quantity <= 0:
      resp = BrokerOrderResponse(
          broker_order_id="",
          client_order_id=request.idempotency_key,
          symbol=request.symbol,
          side=request.side,
          quantity=request.quantity,
          filled_quantity=0,
          average_price=Decimal("0.00"),
          status="REJECTED",
          rejection_reason="QUANTITY_MUST_BE_POSITIVE",
          timestamp_utc=now,
      )
      self._idempotency_cache[request.idempotency_key] = (time.time(), resp)
      return resp

    if request.quantity > self.max_order_quantity:
      resp = BrokerOrderResponse(
          broker_order_id="",
          client_order_id=request.idempotency_key,
          symbol=request.symbol,
          side=request.side,
          quantity=request.quantity,
          filled_quantity=0,
          average_price=Decimal("0.00"),
          status="REJECTED",
          rejection_reason=f"ORDER_QTY_{request.quantity}_EXCEEDS_LIVE_SAFETY_CAP_{self.max_order_quantity}",
          timestamp_utc=now,
      )
      self._idempotency_cache[request.idempotency_key] = (time.time(), resp)
      return resp

    is_nfo = self._resolve_is_nfo(request)

    # HYBRID ROUTING POLICY: Regular trading uses live Angel One wallet (5x MIS).
    # F&O trading strictly executes in paper mode to preserve live capital during testing.
    if is_nfo and self.fno_paper_mode_only:
      paper_broker_id = f"PAPER_FNO_{uuid.uuid4().hex[:12].upper()}"
      fill_price = request.price or Decimal("10.00")
      logger.info(
          "F&O HYBRID ROUTING: Preserving Angel One live wallet. Routing %s %s qty=%s to PAPER TRADING sandbox.",
          request.side,
          request.symbol,
          request.quantity,
      )
      resp = BrokerOrderResponse(
          broker_order_id=paper_broker_id,
          client_order_id=request.idempotency_key,
          symbol=request.symbol,
          side=request.side,
          quantity=request.quantity,
          filled_quantity=request.quantity,
          average_price=fill_price,
          status="FILLED",
          rejection_reason=None,
          timestamp_utc=now,
      )
      self._paper_fno_orders[paper_broker_id] = resp
      self._idempotency_cache[request.idempotency_key] = (time.time(), resp)
      return resp

    exchange = "NFO" if is_nfo else "NSE"

    symbol_token = request.symbol_token or ANGEL_SYMBOL_TOKENS.get(request.symbol.upper())
    if not symbol_token and is_nfo:
      try:
        from app.data.option_chain import AngelOptionChainResolver
        resolver = AngelOptionChainResolver()
        contract = resolver.get_contract_by_symbol(request.symbol)
        if contract:
          symbol_token = contract.token
      except Exception as exc:
        logger.warning("Failed resolving NFO option token for %s: %s", request.symbol, exc)

    if not symbol_token:
      resp = BrokerOrderResponse(
          broker_order_id="",
          client_order_id=request.idempotency_key,
          symbol=request.symbol,
          side=request.side,
          quantity=request.quantity,
          filled_quantity=0,
          average_price=Decimal("0.00"),
          status="REJECTED",
          rejection_reason=f"UNKNOWN_SYMBOL_TOKEN_FOR_{request.symbol}",
          timestamp_utc=now,
      )
      self._idempotency_cache[request.idempotency_key] = (time.time(), resp)
      return resp

    req_order_type = (request.order_type or "MARKET").strip().upper()
    variety = "NORMAL"
    trigger_price_str: str | None = None
    if req_order_type == "MARKET":
      ordertype = "MARKET"
      price_str = "0"
    elif req_order_type == "LIMIT":
      if request.price is None or not request.price.is_finite() or request.price <= 0:
        resp = BrokerOrderResponse(
            broker_order_id="",
            client_order_id=request.idempotency_key,
            symbol=request.symbol,
            side=request.side,
            quantity=request.quantity,
            filled_quantity=0,
            average_price=Decimal("0.00"),
            status="REJECTED",
            rejection_reason="LIMIT_ORDER_PRICE_REQUIRED",
            timestamp_utc=now,
        )
        self._idempotency_cache[request.idempotency_key] = (time.time(), resp)
        return resp
      ordertype = "LIMIT"
      price_str = f"{request.price:.2f}"
    elif req_order_type == "SL-M":
      if request.trigger_price is None or not request.trigger_price.is_finite() or request.trigger_price <= 0:
        resp = BrokerOrderResponse(
            broker_order_id="",
            client_order_id=request.idempotency_key,
            symbol=request.symbol,
            side=request.side,
            quantity=request.quantity,
            filled_quantity=0,
            average_price=Decimal("0.00"),
            status="REJECTED",
            rejection_reason="SLM_TRIGGER_PRICE_REQUIRED",
            timestamp_utc=now,
        )
        self._idempotency_cache[request.idempotency_key] = (time.time(), resp)
        return resp
      variety = "STOPLOSS"
      ordertype = "STOPLOSS_MARKET"
      price_str = "0"
      trigger_price_str = f"{request.trigger_price:.2f}"
    else:
      resp = BrokerOrderResponse(
          broker_order_id="",
          client_order_id=request.idempotency_key,
          symbol=request.symbol,
          side=request.side,
          quantity=request.quantity,
          filled_quantity=0,
          average_price=Decimal("0.00"),
          status="REJECTED",
          rejection_reason=f"UNSUPPORTED_ORDER_TYPE_{req_order_type}",
          timestamp_utc=now,
      )
      self._idempotency_cache[request.idempotency_key] = (time.time(), resp)
      return resp

    product = "INTRADAY" if request.product_type in ("MIS", "INTRADAY") else ("CARRYFORWARD" if is_nfo else "DELIVERY")
    tradingsymbol = self._resolve_tradingsymbol(request.symbol, is_nfo)

    payload = {
        "variety": variety,
        "tradingsymbol": tradingsymbol,
        "symboltoken": symbol_token,
        "transactiontype": request.side.upper(),
        "exchange": exchange,
        "ordertype": ordertype,
        "producttype": product,
        "duration": "DAY",
        "price": price_str,
        "squareoff": "0",
        "stoploss": "0",
        "quantity": str(request.quantity),
    }
    if trigger_price_str is not None:
      payload["triggerprice"] = trigger_price_str
    if request.tag:
      payload["ordertag"] = request.tag

    if not self.is_connected():
      self.connect()

    client = self._get_client()
    data = None
    max_retries = 0
    backoff_delays = [1.0, 2.0, 4.0]

    for attempt in range(max_retries + 1):
      try:
        self._rate_limiter.wait()
        http_resp = client.post(self.PLACE_ORDER_URL, json=payload, headers=self._get_auth_headers())

        # Auto-reconnect on 401 Unauthorized (expired JWT) and retry once
        if http_resp.status_code == 401:
          logger.warning("Angel One JWT expired (401). Re-authenticating with fresh TOTP and retrying order...")
          self._connected = False
          self.jwt_token = None
          self.connect()
          self._rate_limiter.wait()
          http_resp = client.post(self.PLACE_ORDER_URL, json=payload, headers=self._get_auth_headers())

        # Rate Limit 429: Exponential backoff
        if http_resp.status_code == 429:
          if attempt < max_retries:
            delay = backoff_delays[attempt]
            logger.warning("Angel One 429 rate limit hit. Backing off for %.1fs (attempt %d/%d)...", delay, attempt + 1, max_retries)
            time.sleep(delay)
            continue
          else:
            reconciled = self._reconcile_order_from_orderbook(
                request.idempotency_key, request.tag, request.symbol, request.side, request.quantity
            )
            if reconciled:
              self._idempotency_cache[request.idempotency_key] = (time.time(), reconciled)
              return reconciled
            http_resp.raise_for_status()

        # 5xx Server Error: Reconcile before failing
        if http_resp.status_code >= 500:
          logger.warning("Angel One server error (%d). Reconciling against orderbook...", http_resp.status_code)
          reconciled = self._reconcile_order_from_orderbook(
              request.idempotency_key, request.tag, request.symbol, request.side, request.quantity
          )
          if reconciled:
            self._idempotency_cache[request.idempotency_key] = (time.time(), reconciled)
            return reconciled
          http_resp.raise_for_status()

        http_resp.raise_for_status()
        data = http_resp.json()
        break

      except (httpx.TimeoutException, httpx.NetworkError) as net_err:
        logger.warning("Network timeout/error during place_order for %s: %s. Querying orderbook...", request.symbol, net_err)
        reconciled = self._reconcile_order_from_orderbook(
            request.idempotency_key, request.tag, request.symbol, request.side, request.quantity
        )
        if reconciled:
          self._idempotency_cache[request.idempotency_key] = (time.time(), reconciled)
          return reconciled
        resp = BrokerOrderResponse(
            broker_order_id="",
            client_order_id=request.idempotency_key,
            symbol=request.symbol,
            side=request.side,
            quantity=request.quantity,
            filled_quantity=0,
            average_price=Decimal("0.00"),
            status="UNKNOWN",
            rejection_reason=f"TIMEOUT_ORDER_NOT_FOUND: {net_err}",
            timestamp_utc=now,
        )
        self._idempotency_cache[request.idempotency_key] = (time.time(), resp)
        return resp
      except Exception as e:
        logger.error("Angel One place_order HTTP failure for %s: %s", request.symbol, e)
        resp = BrokerOrderResponse(
            broker_order_id="",
            client_order_id=request.idempotency_key,
            symbol=request.symbol,
            side=request.side,
            quantity=request.quantity,
            filled_quantity=0,
            average_price=Decimal("0.00"),
            status="UNKNOWN",
            rejection_reason=f"HTTP_REQUEST_FAILED: {e}",
            timestamp_utc=now,
        )
        self._idempotency_cache[request.idempotency_key] = (time.time(), resp)
        return resp

    if data and data.get("status"):
      orderid = (data.get("data") or {}).get("orderid", "")
      logger.info("Angel One order ACCEPTED: symbol=%s side=%s qty=%s broker_order_id=%s", request.symbol, request.side, request.quantity, orderid)

      if orderid:
        try:
          time.sleep(0.35)
          verif = self.get_order_status(str(orderid))
          if verif:
            verif_fixed = BrokerOrderResponse(
                broker_order_id=verif.broker_order_id,
                client_order_id=request.idempotency_key,
                symbol=verif.symbol,
                side=verif.side,
                quantity=verif.quantity,
                filled_quantity=verif.filled_quantity,
                average_price=verif.average_price,
                status=verif.status,
                rejection_reason=verif.rejection_reason,
                timestamp_utc=verif.timestamp_utc,
            )
            if verif.status in ("REJECTED", "FILLED", "PARTIALLY_FILLED", "CANCELLED"):
              self._idempotency_cache[request.idempotency_key] = (time.time(), verif_fixed)
              return verif_fixed
        except Exception as check_exc:
          logger.warning("Could not verify immediate order status for %s: %s", orderid, check_exc)

      resp = BrokerOrderResponse(
          broker_order_id=str(orderid),
          client_order_id=request.idempotency_key,
          symbol=request.symbol,
          side=request.side,
          quantity=request.quantity,
          filled_quantity=0,
          average_price=request.price or Decimal("0.00"),
          status="ACCEPTED",
          rejection_reason=None,
          timestamp_utc=now,
      )
      self._idempotency_cache[request.idempotency_key] = (time.time(), resp)
      return resp
    else:
      reason = data.get("message") if data else "BROKER_REJECTED"
      if reason and "is not a registered ip" in str(reason).lower():
        pub_ip = os.environ.get("ANGEL_CLIENT_PUBLIC_IP", "current outbound IP")
        reason = f"IP_NOT_WHITELISTED: {reason} (register {pub_ip} in Angel One SmartAPI portal)"
        self._ip_rejected_reason = reason
      resp = BrokerOrderResponse(
          broker_order_id="",
          client_order_id=request.idempotency_key,
          symbol=request.symbol,
          side=request.side,
          quantity=request.quantity,
          filled_quantity=0,
          average_price=Decimal("0.00"),
          status="REJECTED",
          rejection_reason=str(reason),
          timestamp_utc=now,
      )
      self._idempotency_cache[request.idempotency_key] = (time.time(), resp)
      return resp

  def cancel_order(self, broker_order_id: str) -> bool:
    assert_live_mode_authorized()
    if str(broker_order_id).startswith("PAPER_FNO_"):
      if str(broker_order_id) in self._paper_fno_orders:
        ord_resp = self._paper_fno_orders[str(broker_order_id)]
        self._paper_fno_orders[str(broker_order_id)] = BrokerOrderResponse(
            broker_order_id=ord_resp.broker_order_id,
            client_order_id=ord_resp.client_order_id,
            symbol=ord_resp.symbol,
            side=ord_resp.side,
            quantity=ord_resp.quantity,
            filled_quantity=0,
            average_price=Decimal("0.00"),
            status="CANCELLED",
            rejection_reason="CANCELLED_BY_USER",
            timestamp_utc=datetime.now(timezone.utc),
        )
      return True
    if not self.is_connected():
      self.connect()
    payload = {
        "variety": "NORMAL",
        "orderid": str(broker_order_id),
    }
    self._rate_limiter.wait()
    client = self._get_client()
    try:
      resp = client.post(self.CANCEL_ORDER_URL, json=payload, headers=self._get_auth_headers())
      resp.raise_for_status()
      data = resp.json()
      return bool(data.get("status"))
    except Exception:
      return False

  def get_order_status(self, broker_order_id: str) -> BrokerOrderResponse | None:
    assert_live_mode_authorized()
    if str(broker_order_id).startswith("PAPER_FNO_"):
      return self._paper_fno_orders.get(str(broker_order_id))
    if not self.is_connected():
      self.connect()
    self._rate_limiter.wait()
    try:
      resp = self._read_get(self.ORDER_BOOK_URL)
      resp.raise_for_status()
      if not resp.text.strip():
        return None
      data = resp.json()
    except Exception:
      return None

    orders_list = data.get("data") or []
    if not isinstance(orders_list, list):
      return None
    for item in orders_list:
      if str(item.get("orderid")) == str(broker_order_id):
        qty = int(item.get("quantity") or 0)
        filled = int(item.get("filledshares") or 0)
        stat = self._map_orderbook_status(item.get("status") or "", qty, filled)
        avg_price = to_decimal(str(item.get("averageprice") if item.get("averageprice") is not None else "0"))
        sym = self._normalize_broker_symbol(item.get("tradingsymbol") or "")

        return BrokerOrderResponse(
            broker_order_id=str(broker_order_id),
            client_order_id=item.get("clientorderid", ""),
            symbol=sym,
            side=item.get("transactiontype", "BUY"),
            quantity=qty,
            filled_quantity=filled,
            average_price=avg_price,
            status=stat,
            rejection_reason=item.get("text"),
            timestamp_utc=datetime.now(timezone.utc),
        )
    return None

  def get_positions(self) -> list[BrokerPosition]:
    assert_live_mode_authorized()
    if not self.is_connected():
      self.connect()
    self._rate_limiter.wait()
    try:
      resp = self._read_get(self.POSITIONS_URL)
      resp.raise_for_status()
      raw_text = resp.text or ""
      if not raw_text.strip():
        logger.warning("Angel One getPositions returned empty response body (HTTP %s).", resp.status_code)
        return []
      try:
        data = resp.json()
      except ValueError as json_err:
        logger.warning(
            "Angel One getPositions returned non-JSON response (HTTP %s): %s",
            resp.status_code,
            raw_text[:200],
        )
        raise RuntimeError(f"Angel One getPositions returned non-JSON response (HTTP {resp.status_code})") from json_err
    except RuntimeError:
      raise
    except Exception as exc:
      logger.warning("Angel One getPositions query failed: %s", exc)
      raise RuntimeError(f"Angel One getPositions query failed: {exc}") from exc

    if not isinstance(data, dict):
      raise RuntimeError(f"Angel One getPositions returned unexpected payload type: {type(data).__name__}")
    if data.get("status") is False:
      err_msg = str(data.get("message") or data.get("errorcode") or "Unknown broker error")
      if "is not a registered ip" in err_msg.lower():
        pub_ip = os.environ.get("ANGEL_CLIENT_PUBLIC_IP", "current outbound IP")
        raise RuntimeError(
            f"Angel One IP whitelist rejection: {err_msg} (register {pub_ip} in SmartAPI portal)"
        )
      raise RuntimeError(f"Angel One getPositions rejected: {err_msg}")

    pos_list = data.get("data") or []
    if not isinstance(pos_list, list):
      return []
    results: list[BrokerPosition] = []
    for p in pos_list:
      sym = self._normalize_broker_symbol(p.get("tradingsymbol") or "")
      qty = int(p.get("netqty") or 0)
      avg_p = to_decimal(str(p.get("netprice") if p.get("netprice") is not None else "0"))
      ltp = to_decimal(str(p.get("ltp") if p.get("ltp") is not None else avg_p))
      pnl = to_decimal(str(p.get("pnl") if p.get("pnl") is not None else "0"))
      prod = p.get("producttype", "MIS")
      results.append(
          BrokerPosition(
              symbol=sym,
              quantity=qty,
              average_price=avg_p,
              current_price=ltp,
              unrealized_pnl=pnl,
              product=prod,
          )
      )
    return results

  def get_margins(self) -> BrokerMarginInfo:
    assert_live_mode_authorized()
    if not self.is_connected():
      self.connect()
    self._rate_limiter.wait()
    try:
      resp = self._read_get(self.RMS_URL)
      resp.raise_for_status()
      data = resp.json()
    except Exception as e:
      raise RuntimeError(f"Angel One getRMS query failed: {e}") from e

    rms = data.get("data") or {}
    avail_cash = round_paise(to_decimal(str(rms.get("availablecash") if rms.get("availablecash") is not None else "0")))
    exp = to_decimal(str(rms.get("utilisedexposure") if rms.get("utilisedexposure") is not None else "0"))
    deb = to_decimal(str(rms.get("utiliseddebits") if rms.get("utiliseddebits") is not None else "0"))
    used_margin = round_paise(exp + deb)
    total_eq = round_paise(to_decimal(str(rms.get("net") if rms.get("net") is not None else (avail_cash + used_margin))))
    collateral = round_paise(to_decimal(str(rms.get("collateral") if rms.get("collateral") is not None else "0")))

    return BrokerMarginInfo(
        available_cash=avail_cash,
        used_margin=used_margin,
        total_equity=total_eq,
        collateral=collateral,
    )

  def get_nifty_spot_quote(self) -> Decimal:
    """Fetch live NIFTY 50 spot LTP via Angel One market data API.

    Returns the last traded price as a Decimal.
    Raises RuntimeError on any failure (caller must handle with fail-closed logic).
    """
    assert_live_mode_authorized()
    if not self.is_connected():
      self.connect()
    self._rate_limiter.wait()
    client = self._get_client()
    try:
      resp = client.post(
          "https://apiconnect.angelone.in/rest/secure/angelbroking/market/v1/quote",
          json={"mode": "LTP", "exchangeTokens": {"NSE": ["26000"]}},
          headers=self._get_auth_headers(),
      )
      resp.raise_for_status()
      spot_data = (resp.json().get("data") or {}).get("fetched", [])
      if not spot_data:
        raise RuntimeError("Empty spot quote response from Angel One market API for NIFTY (token 26000).")
      ltp_raw = spot_data[0].get("ltp")
      if ltp_raw is None:
        raise RuntimeError("Missing 'ltp' field in Angel One NIFTY spot quote response.")
      return round_paise(to_decimal(str(ltp_raw)))
    except RuntimeError:
      raise
    except Exception as exc:
      raise RuntimeError(f"Angel One NIFTY spot quote fetch failed: {exc}") from exc

  def get_option_ltp(self, symbol_token: str) -> Decimal | None:
    """Fetches current LTP for a single NFO option contract token."""
    assert_live_mode_authorized()
    if not self.is_connected():
      self.connect()
    try:
      self._rate_limiter.wait()
      resp = self._get_client().post(
          "https://apiconnect.angelone.in/rest/secure/angelbroking/market/v1/quote",
          json={"mode": "LTP", "exchangeTokens": {"NFO": [str(symbol_token)]}},
          headers=self._get_auth_headers(),
      )
      if resp.status_code == 200:
        fetched = (resp.json().get("data") or {}).get("fetched", [])
        for item in fetched:
          if str(item.get("symbolToken")) == str(symbol_token):
            p = to_decimal(str(item.get("ltp") or 0))
            if p > Decimal("0"):
              return p
    except Exception as exc:
      logger.warning("Error fetching option LTP for token %s: %s", symbol_token, exc)
    return None

  def get_option_spread_pct(self, symbol_token: str) -> Decimal | None:
    """Fetches bid/ask depth via Angel One FULL quote and returns (ask - bid) / mid."""
    assert_live_mode_authorized()
    if not self.is_connected():
      self.connect()
    try:
      self._rate_limiter.wait()
      resp = self._get_client().post(
          "https://apiconnect.angelone.in/rest/secure/angelbroking/market/v1/quote",
          json={"mode": "FULL", "exchangeTokens": {"NFO": [str(symbol_token)]}},
          headers=self._get_auth_headers(),
      )
      if resp.status_code == 200:
        fetched = (resp.json().get("data") or {}).get("fetched", [])
        for item in fetched:
          if str(item.get("symbolToken")) == str(symbol_token):
            depth = item.get("depth") or {}
            buys = depth.get("buy") or []
            sells = depth.get("sell") or []
            if not buys or not sells:
              return None
            bid = to_decimal(str(buys[0].get("price") or 0))
            ask = to_decimal(str(sells[0].get("price") or 0))
            if bid > Decimal("0") and ask >= bid:
              mid = (bid + ask) / Decimal("2")
              if mid > Decimal("0"):
                return round_price((ask - bid) / mid)
    except Exception as exc:
      logger.warning("Error fetching option depth spread for token %s: %s", symbol_token, exc)
    return None

  def find_budget_option(
      self,
      resolver: Any,
      available_cash: Decimal,
      spot: Decimal,
      target_price: Decimal | None = None,
      option_type: str = "CE",
      expiry: str | None = None,
      min_premium: Decimal = Decimal("3.00"),
      max_premium: Decimal = Decimal("50.00"),
  ) -> tuple[Any, Decimal]:
    """Finds an affordable NIFTY option contract within [min_premium, max_premium] for available cash."""
    assert_live_mode_authorized()
    spot_dec = to_decimal(spot)
    opt_type = option_type.strip().upper()
    if hasattr(resolver, "_ensure_loaded"):
      resolver._ensure_loaded()
    target_expiry = expiry or resolver.get_nearest_expiry("NIFTY") or "23NOV2026"

    from app.data.option_chain import OptionContract
    candidates: list[tuple[Decimal, str, OptionContract]] = []
    for c in getattr(resolver, "_contracts", []):
      if c.get("name") == "NIFTY" and c.get("expiry") == target_expiry and c.get("symbol", "").endswith(opt_type):
        st = to_decimal(str(c.get("strike", 0)))
        if (opt_type == "CE" and st >= spot_dec) or (opt_type == "PE" and st <= spot_dec):
          tok = str(c["token"])
          candidates.append((
              abs(st - spot_dec),
              tok,
              OptionContract(
                  symbol=c["symbol"],
                  token=tok,
                  name=c["name"],
                  strike=st,
                  option_type=opt_type,
                  expiry=c["expiry"],
                  lotsize=c["lotsize"],
                  tick_size=Decimal("0.05"),
                  exchange="NFO",
              ),
          ))

    candidates.sort(key=lambda x: x[0])
    token_to_contract = {tok: con for _, tok, con in candidates}
    candidate_tokens = [tok for _, tok, _ in candidates]

    contract = None
    ltp = Decimal("0.00")
    quotes_fetched = False
    if candidate_tokens and self.is_connected():
      affordable: list[tuple[Any, Decimal]] = []
      try:
        client = self._get_client()
        reauth_attempted = False
        for idx in range(0, min(len(candidate_tokens), 100), 50):
          batch = candidate_tokens[idx : idx + 50]
          for _attempt in range(2):
            self._rate_limiter.wait()
            resp = client.post(
                "https://apiconnect.angelone.in/rest/secure/angelbroking/market/v1/quote",
                json={"mode": "LTP", "exchangeTokens": {"NFO": batch}},
                headers=self._get_auth_headers(),
            )
            payload = resp.json() if resp.status_code == 200 else {}
            err_msg = str(payload.get("message", "")).lower() if isinstance(payload, dict) else ""
            err_code = str(payload.get("errorcode", "")) if isinstance(payload, dict) else ""
            token_invalid = resp.status_code == 401 or (
                isinstance(payload, dict)
                and payload.get("status") is False
                and ("invalid token" in err_msg or err_code == "AG8001")
            )
            if token_invalid and not reauth_attempted:
              reauth_attempted = True
              logger.warning("Angel One token expired/invalid during option quote scan; re-authenticating once...")
              self._connected = False
              self.jwt_token = None
              self.connect()
              continue
            if resp.status_code == 200 and isinstance(payload, dict):
              data_block = payload.get("data")
              if isinstance(data_block, dict):
                quotes_fetched = True
                fetched = data_block.get("fetched", [])
                if isinstance(fetched, list):
                  for item in fetched:
                    if not isinstance(item, dict):
                      continue
                    p = to_decimal(str(item.get("ltp") or 0))
                    tok = str(item.get("symbolToken"))
                    con = token_to_contract.get(tok)
                    if con and min_premium <= p <= max_premium:
                      buffered_cost = p * Decimal(con.lotsize) * Decimal("1.10")
                      if buffered_cost <= available_cash:
                        affordable.append((con, p))
              else:
                quotes_fetched = True
                logger.warning("Angel One option quote scan returned non-dict data payload: %r", data_block)
            break
      except Exception as exc:
        logger.warning("Error scanning candidate option quotes: %s", exc)

      if affordable:
        if target_price is not None:
          contract, ltp = min(affordable, key=lambda pair: abs(pair[1] - target_price))
        else:
          contract, ltp = max(affordable, key=lambda pair: pair[1])
      elif quotes_fetched:
        logger.warning("No %s %s option contracts fit within buffered cash %s", target_expiry, opt_type, available_cash)
        return None, Decimal("0.00")

    if not contract or ltp <= Decimal("0.00"):
      logger.warning("No affordable live %s %s option contract resolved (quotes_fetched=%s); failing closed.", target_expiry, opt_type, quotes_fetched)
      return None, Decimal("0.00")

    total_cost = ltp * Decimal(contract.lotsize)
    if total_cost > available_cash:
      logger.warning("Target option cost %s exceeds available cash %s", total_cost, available_cash)
      return None, ltp

    return contract, ltp


class SmartOrderRouter:
  """Institutional Multi-Broker Smart Order Router (SOR)."""

  def __init__(self, default_gateway: str = "PAPER_INTERNAL"):
    if "LIVE" in default_gateway.upper():
      assert_live_mode_authorized()
    else:
      assert_safe_execution_mode()
    self.gateways: dict[str, BrokerGateway] = {}
    self.default_gateway = default_gateway

  def register_gateway(self, gateway: BrokerGateway) -> None:
    self.gateways[gateway.name] = gateway

  def get_gateway(self, name: str | None = None) -> BrokerGateway:
    target = name or self.default_gateway
    if target not in self.gateways:
      raise KeyError(f"Gateway '{target}' not registered in SOR. Available: {list(self.gateways.keys())}")
    return self.gateways[target]

  def route_order(
      self,
      request: BrokerOrderRequest,
      preferred_gateway: str | None = None,
  ) -> BrokerOrderResponse:
    """Selects best connected gateway and routes order with strict PAPER/LIVE isolation."""
    target = preferred_gateway or self.default_gateway
    is_live_target = "LIVE" in target.upper()
    if is_live_target:
      assert_live_mode_authorized()
    else:
      assert_safe_execution_mode()

    if preferred_gateway and preferred_gateway in self.gateways:
      gw = self.gateways[preferred_gateway]
      if gw.is_connected() and ("LIVE" in gw.name.upper()) == is_live_target:
        return gw.place_order(request)

    connected = [
        gw for gw in self.gateways.values()
        if gw.is_connected() and ("LIVE" in gw.name.upper()) == is_live_target
    ]
    if not connected:
      raise RuntimeError("No connected broker gateways available in SOR!")

    best_gw = min(connected, key=lambda g: g.get_status().latency_ms)
    return best_gw.place_order(request)
