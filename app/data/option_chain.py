"""Angel One NFO Option Chain Resolver and Scrip Master Manager.

Provides dynamic resolution of weekly NIFTY 50 index options (CE/PE),
strike selection based on delta/premium target, and token caching.
"""

from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from decimal import Decimal
import json
import logging
import os
import threading
import httpx
from typing import Any

from app.core.clock import to_ist

logger = logging.getLogger(__name__)

SCRIP_MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"
CACHE_TTL_HOURS = 18


@dataclass(frozen=True)
class OptionContract:
  symbol: str          # e.g. "NIFTY23NOV2624500CE"
  token: str           # e.g. "64116"
  name: str            # "NIFTY"
  strike: Decimal      # Decimal("24500.00")
  option_type: str     # "CE" or "PE"
  expiry: str          # "23NOV2026"
  lotsize: int         # 65
  tick_size: Decimal   # Decimal("0.05")
  exchange: str = "NFO"


class AngelOptionChainResolver:
  """Manages local cache of Angel One OpenAPI Scrip Master and resolves NFO contracts."""

  def __init__(self, cache_dir: str | None = None):
    self.cache_dir = cache_dir or os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        ".cache",
    )
    os.makedirs(self.cache_dir, exist_ok=True)
    self.cache_file = os.path.join(self.cache_dir, "angel_nfo_options.json")
    self._contracts: list[dict] = []
    self._loaded: bool = False
    self._load_lock = threading.Lock()
    self._warming: bool = False

  def _ensure_loaded(self) -> None:
    with self._load_lock:
      if not self._loaded and not self._contracts:
        self._load_or_fetch()
        self._loaded = True

  def warm_cache_async(self) -> None:
    """Pre-warms the NFO Scrip Master cache in a background daemon thread without blocking."""
    if self._loaded or self._warming:
      return
    self._warming = True

    def _bg() -> None:
      try:
        self._ensure_loaded()
      finally:
        self._warming = False

    threading.Thread(target=_bg, daemon=True, name="nfo_scrip_master_warm").start()

  def _is_cache_valid(self) -> bool:
    if not os.path.exists(self.cache_file):
      return False
    try:
      mtime = datetime.fromtimestamp(os.path.getmtime(self.cache_file), tz=timezone.utc)
      age = datetime.now(timezone.utc) - mtime
      return age < timedelta(hours=CACHE_TTL_HOURS)
    except Exception:
      return False

  def _load_or_fetch(self) -> None:
    if self._is_cache_valid():
      try:
        with open(self.cache_file, "r", encoding="utf-8") as f:
          self._contracts = json.load(f)
        logger.info("Loaded %d NFO option contracts from local cache.", len(self._contracts))
        return
      except Exception as exc:
        logger.warning("Failed loading cached NFO master: %s. Re-fetching...", exc)

    self._fetch_and_cache()

  def _fetch_and_cache(self) -> None:
    logger.info("Fetching fresh Angel One Scrip Master from %s ...", SCRIP_MASTER_URL)
    try:
      with httpx.Client(timeout=30.0) as client:
        resp = client.get(SCRIP_MASTER_URL)
        resp.raise_for_status()
        raw = resp.json()

      # Filter exclusively for NFO index options (NIFTY, BANKNIFTY) to keep cache tiny (~2MB vs 35MB)
      filtered = [
          {
              "symbol": x.get("symbol", ""),
              "token": x.get("token", ""),
              "name": x.get("name", ""),
              "strike": str(Decimal(str(x["strike"])) / Decimal("100")),
              "lotsize": int(x["lotsize"]),
              "expiry": x.get("expiry", ""),
              "instrumenttype": x.get("instrumenttype", ""),
              "exch_seg": x.get("exch_seg", "NFO"),
              "tick_size": str(Decimal(str(x["tick_size"])) / Decimal("100")),
          }
          for x in raw
          if x.get("name") in ("NIFTY", "BANKNIFTY")
          and x.get("exch_seg") == "NFO"
          and x.get("instrumenttype") == "OPTIDX"
      ]

      with open(self.cache_file, "w", encoding="utf-8") as f:
        json.dump(filtered, f)

      self._contracts = filtered
      logger.info("Cached %d NFO index option contracts successfully.", len(filtered))
    except Exception as exc:
      logger.error("Failed fetching Angel One Scrip Master: %s", exc)
      if os.path.exists(self.cache_file):
        with open(self.cache_file, "r", encoding="utf-8") as f:
          self._contracts = json.load(f)

  def get_nearest_expiry(self, underlying: str = "NIFTY", non_blocking: bool = False) -> str | None:
    """Finds the nearest active weekly expiry string (e.g. '23NOV2026')."""
    if non_blocking and not self._loaded and not self._is_cache_valid():
      self.warm_cache_async()
      return None
    self._ensure_loaded()
    expiries = set(
        c["expiry"] for c in self._contracts if c["name"] == underlying and c["expiry"]
    )
    if not expiries:
      return None

    def _parse_exp(exp_str: str) -> datetime:
      try:
        return datetime.strptime(exp_str.strip(), "%d%b%Y")
      except ValueError:
        return datetime.max

    ist_today = to_ist(datetime.now(timezone.utc)).date()
    valid = [e for e in expiries if _parse_exp(e).date() >= ist_today]
    if not valid:
      return sorted(list(expiries), key=_parse_exp)[0]
    return sorted(valid, key=_parse_exp)[0]

  def resolve_strike(
      self,
      underlying: str,
      option_type: str,     # "CE" or "PE"
      spot_price: Decimal,
      offset_strikes: int = 1,  # 1-2 strikes OTM for optimal delta 0.35-0.45
      expiry: str | None = None,
  ) -> OptionContract | None:
    """Selects target OTM option contract based on underlying spot price."""
    self._ensure_loaded()
    opt_type = option_type.upper()
    target_exp = expiry or self.get_nearest_expiry(underlying)
    if not target_exp:
      return None

    # Strike step for NIFTY is 50 points; for BANKNIFTY is 100 points
    step = Decimal("50") if underlying == "NIFTY" else Decimal("100")
    spot_price = Decimal(str(spot_price))

    # Calculate ATM base strike
    atm_strike = round(spot_price / step) * step

    # Calculate target OTM strike
    if opt_type == "CE":
      target_strike = atm_strike + (offset_strikes * step)
    else:
      target_strike = atm_strike - (offset_strikes * step)

    # Search for matching contract in cached records
    for c in self._contracts:
      if (
          c["name"] == underlying
          and c["expiry"] == target_exp
          and abs(Decimal(str(c["strike"])) - target_strike) < Decimal("0.01")
          and c["symbol"].endswith(opt_type)
      ):
        return OptionContract(
            symbol=c["symbol"],
            token=c["token"],
            name=c["name"],
            strike=Decimal(str(c["strike"])),
            option_type=opt_type,
            expiry=c["expiry"],
            lotsize=c["lotsize"],
            tick_size=Decimal(str(c["tick_size"])),
            exchange="NFO",
        )

    # Fallback to closest available strike
    candidates = [
        c for c in self._contracts
        if c["name"] == underlying
        and c["expiry"] == target_exp
        and c["symbol"].endswith(opt_type)
    ]
    if not candidates:
      return None

    best = min(candidates, key=lambda x: abs(Decimal(str(x["strike"])) - target_strike))
    return OptionContract(
        symbol=best["symbol"],
        token=best["token"],
        name=best["name"],
        strike=Decimal(str(best["strike"])),
        option_type=opt_type,
        expiry=best["expiry"],
        lotsize=best["lotsize"],
        tick_size=Decimal(str(best["tick_size"])),
        exchange="NFO",
    )

  def find_budget_strike(
      self,
      underlying: str,
      option_type: str,
      max_budget_inr: Decimal,
      target_premium_inr: Decimal = Decimal("9.50"),
      client: Any = None,
      headers: dict | None = None,
      spot_price: Decimal | None = None,
      prefer_high_delta: bool = False,
  ) -> tuple[OptionContract | None, Decimal]:
    """Finds an OTM option contract whose lot cost is strictly within max_budget_inr using live quotes."""
    self._ensure_loaded()
    target_exp = self.get_nearest_expiry(underlying)
    if not target_exp:
      return None, Decimal("0.00")

    opt_type = option_type.upper()
    candidates = [
        c for c in self._contracts
        if c["name"] == underlying
        and c["expiry"] == target_exp
        and c["symbol"].endswith(opt_type)
    ]
    if not candidates:
      return None, Decimal("0.00")

    if client is None or not headers or spot_price is None:
      raise RuntimeError("Authenticated option quotes and spot price are required.")
    candidates.sort(key=lambda c: abs(Decimal(str(c["strike"])) - spot_price))
    tokens = [str(c["token"]) for c in candidates[:30]]
    resp = client.post(
        "https://apiconnect.angelone.in/rest/secure/angelbroking/market/v1/quote",
        json={"mode": "LTP", "exchangeTokens": {"NFO": tokens}}, headers=headers,
    )
    resp.raise_for_status()
    data = resp.json()
    data_block = data.get("data")
    fetched = data_block.get("fetched", []) if isinstance(data_block, dict) else []
    if not data.get("status") or not fetched:
      raise RuntimeError("Broker returned no usable option quotes.")
    valid = []
    for item in fetched:
      contract = self.get_contract_by_symbol(item.get("tradingSymbol", ""))
      if contract is None or contract.token not in tokens:
        continue
      premium = Decimal(str(item.get("ltp", "0")))
      if premium.is_finite() and premium > 0 and premium * contract.lotsize <= max_budget_inr:
        valid.append((contract, premium))
    if valid:
      if prefer_high_delta or max_budget_inr >= Decimal("20000.00"):
        return min(valid, key=lambda pair: abs(pair[0].strike - spot_price))
      return min(valid, key=lambda pair: abs(pair[1] - target_premium_inr))
    return None, Decimal("0.00")


  def get_contract_by_symbol(self, symbol: str) -> OptionContract | None:
    """Resolves an OptionContract directly by its trading symbol."""
    self._ensure_loaded()
    sym = symbol.strip().upper()
    for c in self._contracts:
      if c["symbol"].upper() == sym:
        opt_type = "CE" if sym.endswith("CE") else ("PE" if sym.endswith("PE") else "FUT")
        return OptionContract(
            symbol=c["symbol"],
            token=c["token"],
            name=c["name"],
            strike=Decimal(str(c["strike"])),
            option_type=opt_type,
            expiry=c["expiry"],
            lotsize=c["lotsize"],
            tick_size=Decimal(str(c["tick_size"])),
            exchange="NFO",
        )
    return None
