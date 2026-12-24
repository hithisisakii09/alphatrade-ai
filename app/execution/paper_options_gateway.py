"""Read-only Angel One NFO quote adapter with PAPER-only simulated option fills."""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import logging
import os
import threading
import time
from typing import Any
import uuid

import httpx

from app.core.execution_guard import assert_paper_mode
from app.core.money import round_to_tick, to_decimal
from app.execution.gateway import (
    BrokerMarginInfo,
    BrokerOrderRequest,
    BrokerOrderResponse,
    GatewayConnectionStatus,
)

logger = logging.getLogger(__name__)

ANGEL_QUOTE_URL = "https://apiconnect.angelone.in/rest/secure/angelbroking/market/v1/quote/"
NIFTY_SPOT_TOKEN = "99926000"


class PaperOptionsQuoteGateway:
  """Fetches REAL read-only Angel One NFO quotes and executes PAPER-only simulated fills.

  Hard safety invariants:
  - Asserts PAPER mode (never inherits live BrokerGateway).
  - fno_paper_mode_only is permanently True.
  - NEVER calls Angel One placeOrder, modifyOrder, or cancelOrder.
  - NEVER returns hardcoded/synthetic option premiums (fails closed with None / (None, 0.00)).
  """

  def __init__(
      self,
      provider: Any,
      reference_capital: Decimal = Decimal("5000.00"),
      ledger_cash_fn: Any = None,
      http_client: httpx.Client | None = None,
      name: str = "PAPER_OPTIONS_LIVE_QUOTES",
      quote_cache_ttl_seconds: float = 10.0,
      min_request_interval_seconds: float = 0.35,
  ):
    assert_paper_mode()
    self.name = name
    self.provider = provider
    self.reference_capital = to_decimal(reference_capital)
    self._ledger_cash_fn = ledger_cash_fn
    self._http = http_client or httpx.Client(timeout=8.0)
    self.fno_paper_mode_only: bool = True
    self._connected: bool = True
    self._quote_cache_ttl_seconds = float(quote_cache_ttl_seconds)
    self._min_request_interval_seconds = float(min_request_interval_seconds)
    self._quote_cache: dict[tuple[str, str, str], tuple[float, dict[str, Any]]] = {}
    self._last_request_monotonic: float = 0.0
    self._quote_lock = threading.Lock()

  def connect(self) -> bool:
    self._connected = True
    return True

  def is_connected(self) -> bool:
    return self._connected

  def disconnect(self) -> None:
    self._connected = False

  def get_margins(self) -> BrokerMarginInfo:
    cash = self.reference_capital
    if self._ledger_cash_fn is not None:
      try:
        fetched = self._ledger_cash_fn()
        if fetched is not None and to_decimal(fetched) > Decimal("0"):
          cash = to_decimal(fetched)
      except Exception as exc:
        logger.warning("PaperOptionsQuoteGateway ledger cash read failed: %s", exc)
    return BrokerMarginInfo(available_cash=cash, used_margin=Decimal("0.00"), total_equity=cash)

  def _ensure_auth_headers(self, force_login: bool = False) -> dict[str, str] | None:
    prov = self.provider
    if prov is None:
      return None
    if force_login or not getattr(prov, "jwt_token", None):
      if hasattr(prov, "login") and getattr(prov, "password", None):
        try:
          prov.login()
        except Exception as exc:
          logger.warning("Read-only Angel SmartAPI auth failed for NFO quotes: %s", exc)
          return None
    jwt_tok = getattr(prov, "jwt_token", None)
    api_key = getattr(prov, "api_key", None)
    if not jwt_tok or not api_key:
      return None
    auth = jwt_tok if str(jwt_tok).startswith("Bearer ") else f"Bearer {jwt_tok}"
    return {
        "Authorization": auth,
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-UserType": "USER",
        "X-SourceID": "WEB",
        "X-ClientLocalIP": os.environ.get("ANGEL_CLIENT_LOCAL_IP", "127.0.0.1"),
        "X-ClientPublicIP": os.environ.get("ANGEL_CLIENT_PUBLIC_IP", "127.0.0.1"),
        "X-MACAddress": os.environ.get("ANGEL_MAC_ADDRESS", "00:00:00:00:00:00"),
        "X-PrivateKey": str(api_key),
    }

  def _fetch_quote(self, mode: str, exchange: str, token: str) -> dict[str, Any] | None:
    cache_key = (mode, exchange, str(token))
    now_mono = time.monotonic()
    with self._quote_lock:
      cached = self._quote_cache.get(cache_key)
      if cached is not None and (now_mono - cached[0]) < self._quote_cache_ttl_seconds:
        return cached[1]
      wait_s = self._min_request_interval_seconds - (now_mono - self._last_request_monotonic)
      if wait_s > 0:
        time.sleep(wait_s)
      self._last_request_monotonic = time.monotonic()

    payload = {"mode": mode, "exchangeTokens": {exchange: [str(token)]}}
    for attempt in range(2):
      headers = self._ensure_auth_headers(force_login=(attempt == 1))
      if not headers:
        return None
      try:
        resp = self._http.post(ANGEL_QUOTE_URL, json=payload, headers=headers)
      except Exception as exc:
        logger.warning("NFO read-only quote request failed (%s %s:%s): %s", mode, exchange, token, exc)
        return None
      if resp.status_code == 401 and attempt == 0:
        continue
      if resp.status_code != 200:
        logger.warning("NFO read-only quote HTTP %s (%s %s:%s)", resp.status_code, mode, exchange, token)
        return None
      try:
        body = resp.json()
      except Exception:
        return None
      if not body.get("status"):
        err_msg = str(body.get("message", ""))
        err_code = str(body.get("errorcode", ""))
        if attempt == 0 and ("Invalid Token" in err_msg or err_code == "AG8001"):
          continue
        logger.warning("NFO quote rejected by broker (%s %s:%s): %s %s", mode, exchange, token, err_code, err_msg)
        return None
      data = body.get("data")
      if not isinstance(data, dict):
        return None
      fetched = data.get("fetched") or []
      if not fetched or not isinstance(fetched[0], dict):
        return None
      with self._quote_lock:
        self._quote_cache[cache_key] = (time.monotonic(), fetched[0])
      return fetched[0]
    return None

  def get_nifty_spot_quote(self) -> Decimal:
    row = self._fetch_quote("LTP", "NSE", NIFTY_SPOT_TOKEN)
    if row is None or row.get("ltp") is None:
      raise RuntimeError("QUOTE_UNAVAILABLE: NIFTY spot live quote unavailable.")
    ltp = to_decimal(str(row["ltp"]))
    if not ltp.is_finite() or ltp <= Decimal("0"):
      raise RuntimeError("QUOTE_UNAVAILABLE: NIFTY spot live quote invalid.")
    return ltp

  def get_option_ltp(self, symbol_token: str) -> Decimal | None:
    row = self._fetch_quote("LTP", "NFO", symbol_token)
    if row is None or row.get("ltp") is None:
      return None
    ltp = to_decimal(str(row["ltp"]))
    if not ltp.is_finite() or ltp <= Decimal("0"):
      return None
    return ltp

  def get_option_quote_full(self, symbol_token: str) -> dict[str, Decimal | None] | None:
    row = self._fetch_quote("FULL", "NFO", symbol_token)
    if row is None:
      return None
    ltp = to_decimal(str(row["ltp"])) if row.get("ltp") is not None else None
    depth = row.get("depth") if isinstance(row.get("depth"), dict) else {}
    buys = depth.get("buy") or []
    sells = depth.get("sell") or []
    bid = to_decimal(str(buys[0]["price"])) if buys and isinstance(buys[0], dict) and buys[0].get("price") is not None else None
    ask = to_decimal(str(sells[0]["price"])) if sells and isinstance(sells[0], dict) and sells[0].get("price") is not None else None
    spread_pct: Decimal | None = None
    if bid is not None and ask is not None and bid > Decimal("0") and ask >= bid:
      mid = (bid + ask) / Decimal("2")
      if mid > Decimal("0"):
        spread_pct = (ask - bid) / mid
    return {"ltp": ltp, "bid": bid, "ask": ask, "spread_pct": spread_pct}

  def get_option_spread_pct(self, symbol_token: str) -> Decimal | None:
    q = self.get_option_quote_full(symbol_token)
    return q["spread_pct"] if q is not None else None

  def find_budget_option(
      self,
      resolver: Any,
      available_cash: Decimal,
      spot: Decimal,
      target_price: Decimal | None = None,
      option_type: str = "CE",
      expiry: str | None = None,
      min_premium: Decimal | None = None,
      prefer_high_delta: bool = False,
  ) -> tuple[Any | None, Decimal]:
    """Resolves a real NIFTY option contract and real live Angel One LTP; fails closed."""
    spot_dec = to_decimal(spot)
    budget = to_decimal(available_cash)
    floor_p = to_decimal(min_premium) if min_premium is not None else Decimal("3.00")
    offsets = (0, 1, 2, 3, 4, 5, 6) if prefer_high_delta else (1, 2, 3, 4, 5, 6)
    for offset in offsets:
      kwargs: dict[str, Any] = {"offset_strikes": offset}
      if expiry is not None:
        kwargs["expiry"] = expiry
      contract = resolver.resolve_strike("NIFTY", option_type, spot_dec, **kwargs)
      if not contract:
        continue
      ltp = self.get_option_ltp(contract.token)
      if ltp is None or ltp < floor_p:
        continue
      notional = ltp * Decimal(contract.lotsize)
      if budget > Decimal("0") and notional > budget:
        continue
      return contract, ltp
    return None, Decimal("0.00")

  def place_order(self, request: BrokerOrderRequest) -> BrokerOrderResponse:
    """Records a simulated PAPER-only fill. NEVER calls any live broker order API."""
    if request.exchange.upper() != "NFO":
      raise RuntimeError(f"PaperOptionsQuoteGateway refuses non-NFO exchange: {request.exchange}")
    ref_price = to_decimal(request.price) if request.price is not None else Decimal("0.00")
    now_utc = datetime.now(timezone.utc)
    if ref_price <= Decimal("0"):
      return BrokerOrderResponse(
          broker_order_id="",
          client_order_id=request.idempotency_key,
          symbol=request.symbol,
          side=request.side,
          quantity=request.quantity,
          status="REJECTED",
          filled_quantity=0,
          average_price=None,
          rejection_reason="QUOTE_UNAVAILABLE",
          timestamp_utc=now_utc,
      )
    slip_mult = Decimal("1.0005") if request.side.upper() == "BUY" else Decimal("0.9995")
    fill_price = round_to_tick(ref_price * slip_mult, Decimal("0.05"))
    return BrokerOrderResponse(
        broker_order_id=f"PAPER_FNO_{uuid.uuid4().hex[:12].upper()}",
        client_order_id=request.idempotency_key,
        symbol=request.symbol,
        side=request.side,
        quantity=request.quantity,
        status="FILLED",
        filled_quantity=request.quantity,
        average_price=fill_price,
        rejection_reason=None,
        timestamp_utc=now_utc,
    )

  def cancel_order(self, broker_order_id: str) -> bool:
    return True

  def get_order_status(self, broker_order_id: str) -> BrokerOrderResponse:
    return BrokerOrderResponse(
        broker_order_id=broker_order_id,
        client_order_id=broker_order_id,
        symbol="",
        side="",
        quantity=0,
        status="FILLED",
        filled_quantity=0,
        average_price=None,
        rejection_reason=None,
        timestamp_utc=datetime.now(timezone.utc),
    )

  def get_positions(self) -> list[dict[str, Any]]:
    return []

  def get_status(self) -> GatewayConnectionStatus:
    return GatewayConnectionStatus(
        gateway_name=self.name,
        protocol="REST_READONLY_QUOTE",
        is_connected=self._connected,
        last_heartbeat_utc=datetime.now(timezone.utc),
    )
