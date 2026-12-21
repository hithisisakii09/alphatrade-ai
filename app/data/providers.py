"""Read-only market data adapters for Angel One SmartAPI, FYERS API v3, Upstox v3, and local fixtures."""

import base64
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import hmac
import logging
import math
import os
import struct
import threading
import time
import json
from typing import Protocol
import httpx

from app.core.clock import IST, to_ist
from app.core.execution_guard import (
    assert_paper_mode,
    assert_safe_execution_mode,
    is_live_mode_authorized,
)
from app.core.money import round_price
from app.data.models import CandleBar

logger = logging.getLogger(__name__)


class ProviderAuthenticationError(RuntimeError):
  """Raised when broker API credentials are missing, expired, or rejected."""


class ProviderDataError(RuntimeError):
  """Raised when broker API returns an error or invalid payload."""


def generate_totp(secret: str, digits: int = 6, interval: int = 30) -> str:
  """Generates an RFC 6238 Time-based One-Time Password (TOTP) using standard library crypto."""
  cleaned = secret.upper().replace(" ", "")
  padded = cleaned + "=" * (-len(cleaned) % 8)
  key = base64.b32decode(padded)
  counter = int(time.time()) // interval
  counter_bytes = struct.pack(">Q", counter)
  mac = hmac.new(key, counter_bytes, hashlib.sha1).digest()
  offset = mac[-1] & 0x0F
  code = (struct.unpack(">I", mac[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
  return str(code).zfill(digits)


class _RateLimiter:
  """Enforces maximum request throughput (e.g. <= 3 req/sec for Angel One)."""

  def __init__(self, min_interval_sec: float = 0.35):
    self.min_interval = min_interval_sec
    self.last_call = 0.0
    self._lock = threading.Lock()

  def wait(self) -> None:
    with self._lock:
      now = time.monotonic()
      elapsed = now - self.last_call
      if self.last_call > 0.0 and elapsed < self.min_interval:
        time.sleep(self.min_interval - elapsed)
      self.last_call = time.monotonic()


# Built-in symbol token dictionary for top liquid NSE cash equities
ANGEL_SYMBOL_TOKENS: dict[str, str] = {
    "RELIANCE": "2885",
    "TCS": "11536",
    "INFY": "1594",
    "HDFCBANK": "1333",
    "ICICIBANK": "4963",
    "SBIN": "3045",
    "BHARTIARTL": "10604",
    "ITC": "1660",
    "KOTAKBANK": "1922",
    "LT": "11483",
    "AXISBANK": "5900",
    "HINDUNILVR": "1394",
    "BAJFINANCE": "317",
    "MARUTI": "10999",
    "TITAN": "3506",
    "SUNPHARMA": "3351",
    "TATAMOTORS": "3456",
    "NTPC": "11630",
    "POWERGRID": "14977",
    "TATASTEEL": "3499",
    "WIPRO": "3787",
    "HCLTECH": "7229",
    "ASIANPAINT": "236",
    "ULTRACEMCO": "11532",
    "BEL": "383",
    "NIFTY": "99926000",
}


def _parse_iso_or_ist_timestamp(raw_ts: str) -> datetime:
  raw_ts = str(raw_ts).strip()
  if "T" in raw_ts:
    ts = datetime.fromisoformat(raw_ts)
    if ts.tzinfo is None:
      ts = ts.replace(tzinfo=IST)
  else:
    try:
      ts = datetime.strptime(raw_ts, "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
    except ValueError:
      ts = datetime.strptime(raw_ts, "%Y-%m-%d %H:%M").replace(tzinfo=IST)
  return ts.astimezone(timezone.utc)


class MarketDataProvider(Protocol):
  provider_name: str

  def fetch_1m_candles(self, symbol: str, start_utc: datetime, end_utc: datetime) -> list[CandleBar]:
    ...


class AngelSmartAPIDataProvider:
  """Read-only adapter for Angel One SmartAPI Historical Candles (M0 Primary)."""

  provider_name = "ANGEL_SMARTAPI"
  BASE_URL = "https://apiconnect.angelone.in"
  LOGIN_URL = "https://apiconnect.angelone.in/rest/auth/angelbroking/user/v1/loginByPassword"

  def __init__(
      self,
      api_key: str | None = None,
      client_code: str | None = None,
      totp_secret: str | None = None,
      password: str | None = None,
      jwt_token: str | None = None,
  ):
    assert_safe_execution_mode()
    self.api_key = api_key or os.environ.get("ANGEL_API_KEY")
    self.client_code = client_code or os.environ.get("ANGEL_CLIENT_CODE")
    self.totp_secret = totp_secret or os.environ.get("ANGEL_TOTP_SECRET")
    self.password = password or os.environ.get("ANGEL_PASSWORD")
    self.jwt_token = jwt_token or os.environ.get("ANGEL_JWT_TOKEN")
    self.feed_token: str | None = None
    self.refresh_token: str | None = None
    self._rate_limiter = _RateLimiter(min_interval_sec=2.0)
    self._rate_limit_until: float = 0.0
    self._client = httpx.Client(timeout=8.0)
    self.cache_dir = os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        ".cache",
    )

  def _get_client(self) -> httpx.Client:
    if not hasattr(self, "_client") or self._client is None or self._client.is_closed:
      self._client = httpx.Client(timeout=8.0)
    return self._client

  def close(self) -> None:
    if hasattr(self, "_client") and self._client and not self._client.is_closed:
      self._client.close()

  def __del__(self) -> None:
    self.close()

  def _load_cached_session(self) -> None:
    """Legacy caches are ignored; broker credentials stay in memory."""
    return

  def _save_cached_session(self) -> None:
    """Never write broker session credentials to disk."""
    return

  def resolve_symbol_token(self, symbol: str) -> str | None:
    name = symbol.upper()
    try:
      config_path = os.path.join(
          os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
          "config",
          "instruments.json",
      )
      with open(config_path, "r", encoding="utf-8") as handle:
        instrument = (json.load(handle).get(name) or {})
      token = instrument.get("token")
      if token:
        return str(token)
    except Exception as exc:
      logger.warning("Instrument master lookup failed for %s: %s", name, exc)
    return ANGEL_SYMBOL_TOKENS.get(name)

  def login(self, password: str | None = None) -> str:
    """Authenticates via Angel One login API using clientcode, password/MPIN, and TOTP."""
    assert_safe_execution_mode()
    pwd = password or self.password
    if not pwd:
      raise ProviderAuthenticationError(
          "ANGEL_PASSWORD (or MPIN) is required for automated Angel One session login."
      )
    if not self.client_code:
      raise ProviderAuthenticationError("ANGEL_CLIENT_CODE is required for Angel One login.")
    if not self.totp_secret:
      raise ProviderAuthenticationError("ANGEL_TOTP_SECRET is required for Angel One login.")
    if not self.api_key:
      raise ProviderAuthenticationError("ANGEL_API_KEY is required for Angel One login.")

    totp = generate_totp(self.totp_secret)
    url = self.LOGIN_URL
    payload = {
        "clientcode": self.client_code,
        "password": pwd,
        "totp": totp,
    }
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-UserType": "USER",
        "X-SourceID": "WEB",
        "X-ClientLocalIP": "127.0.0.1",
        "X-ClientPublicIP": os.environ.get("ANGEL_CLIENT_PUBLIC_IP", "127.0.0.1"),
        "X-MACAddress": os.environ.get("ANGEL_MAC_ADDRESS", "02:00:00:00:00:00"),
        "X-PrivateKey": self.api_key,
    }

    self._rate_limiter.wait()
    client = self._get_client()
    try:
      resp = client.post(url, json=payload, headers=headers)
      resp.raise_for_status()
      data = resp.json()
    except Exception as e:
      raise ProviderAuthenticationError(f"Angel One HTTP login failed: {e}") from e
    if not data.get("status"):
      raise ProviderAuthenticationError(
          f"Angel One login failed: {data.get('message', data.get('errorcode', 'Unknown error'))}"
      )
    tokens = data.get("data", {})
    self.jwt_token = tokens.get("jwtToken")
    self.feed_token = tokens.get("feedToken")
    self.refresh_token = tokens.get("refreshToken")
    self._save_cached_session()
    return self.jwt_token

  def parse_angel_response(self, symbol: str, raw_candles: list[list]) -> list[CandleBar]:
    """Parses Angel One getCandleData [timestamp_str, open, high, low, close, volume] records."""
    bars: list[CandleBar] = []
    for row in raw_candles:
      ts_utc = _parse_iso_or_ist_timestamp(str(row[0]))
      bars.append(
          CandleBar(
              symbol=symbol,
              interval_minutes=1,
              timestamp_utc=ts_utc,
              open=Decimal(str(row[1])),
              high=Decimal(str(row[2])),
              low=Decimal(str(row[3])),
              close=Decimal(str(row[4])),
              volume=int(row[5]),
              source=self.provider_name,
          )
      )
    return bars

  def fetch_1m_candles(
      self,
      symbol: str,
      start_utc: datetime,
      end_utc: datetime,
      symbol_token: str | None = None,
      max_retries: int = 2,
  ) -> list[CandleBar]:
    """Fetches 1-minute historical candles from Angel One getCandleData."""
    assert_safe_execution_mode()
    token = symbol_token or self.resolve_symbol_token(symbol)
    if not token:
      raise ProviderDataError(
          f"No Angel One symbol token found for symbol '{symbol}'. Use resolve_symbol_token or supply symbol_token."
      )

    if not self.jwt_token:
      if self.password:
        self.login()
      else:
        raise ProviderAuthenticationError(
            "Angel One SmartAPI authentication required: neither ANGEL_JWT_TOKEN nor ANGEL_PASSWORD provided in .env."
        )

    fromdate = to_ist(start_utc).strftime("%Y-%m-%d %H:%M")
    todate = to_ist(end_utc).strftime("%Y-%m-%d %H:%M")

    url = f"{self.BASE_URL}/rest/secure/angelbroking/historical/v1/getCandleData"
    payload = {
        "exchange": "NSE",
        "symboltoken": token,
        "interval": "ONE_MINUTE",
        "fromdate": fromdate,
        "todate": todate,
    }
    auth_header = self.jwt_token if self.jwt_token.startswith("Bearer ") else f"Bearer {self.jwt_token}"
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "X-UserType": "USER",
        "X-SourceID": "WEB",
        "X-ClientLocalIP": "127.0.0.1",
        "X-ClientPublicIP": os.environ.get("ANGEL_CLIENT_PUBLIC_IP", "127.0.0.1"),
        "X-MACAddress": os.environ.get("ANGEL_MAC_ADDRESS", "02:00:00:00:00:00"),
        "X-PrivateKey": self.api_key or "",
        "Authorization": auth_header,
    }

    reauthenticated = False
    if time.time() < getattr(self, "_rate_limit_until", 0.0):
      raise ProviderDataError("Angel SmartAPI rate-limit cooldown active.")
    for attempt in range(max_retries):
      self._rate_limiter.wait()
      try:
        client = self._get_client()
        resp = client.post(url, json=payload, headers=headers)
        if resp.status_code == 429 or (resp.status_code == 403 and "exceeding access rate" in resp.text.lower()):
          if attempt < max_retries - 1:
            time.sleep(min(3.0, 1.2 * (2**attempt)))
            continue
          self._rate_limit_until = time.time() + 15.0
          raise ProviderDataError(
              f"[{datetime.now(timezone.utc).isoformat()}] Angel SmartAPI rate limit (429) exhausted after {max_retries} attempts."
          )
        if resp.status_code == 401:
          if self.password and not reauthenticated:
            reauthenticated = True
            self.login()
            headers["Authorization"] = (
                self.jwt_token if self.jwt_token.startswith("Bearer ") else f"Bearer {self.jwt_token}"
            )
            continue
          raise ProviderAuthenticationError(f"Angel SmartAPI unauthorized (401): {resp.text}")
        if resp.status_code == 403:
          raise ProviderAuthenticationError(f"Angel SmartAPI forbidden (403): {resp.text}")
        resp.raise_for_status()
        data = resp.json()
        if not data.get("status"):
          msg = str(data.get("message", data))
          err_code = str(data.get("errorcode", ""))
          if ("token" in msg.lower() or "invalid" in msg.lower() or err_code == "AG8001") and self.password and not reauthenticated:
            reauthenticated = True
            logger.info("Angel One session token expired or invalid; re-authenticating via TOTP...")
            self.login()
            headers["Authorization"] = (
                self.jwt_token if self.jwt_token.startswith("Bearer ") else f"Bearer {self.jwt_token}"
            )
            continue
          raise ProviderDataError(f"Angel SmartAPI error: {data.get('message', data)}")
        raw_candles = data.get("data", []) or []
        return self.parse_angel_response(symbol, raw_candles)
      except httpx.HTTPError as e:
        if attempt == max_retries - 1:
          raise ProviderDataError(f"Angel SmartAPI network failure after {max_retries} attempts: {e}") from e
        time.sleep(1.0 * (2**attempt))
    raise ProviderDataError(f"Angel SmartAPI failed to fetch candles for {symbol} after {max_retries} attempts.")


class FyersV3DataProvider:
  """Read-only adapter for FYERS API v3 Historical Candles (M0 Secondary)."""

  provider_name = "FYERS_V3"

  def __init__(self, app_id: str | None = None, access_token: str | None = None):
    assert_safe_execution_mode()
    self.app_id = app_id or os.environ.get("FYERS_APP_ID")
    self.access_token = access_token or os.environ.get("FYERS_ACCESS_TOKEN")

  def parse_fyers_response(self, symbol: str, raw_candles: list[list]) -> list[CandleBar]:
    bars: list[CandleBar] = []
    for row in raw_candles:
      ts_utc = datetime.fromtimestamp(int(row[0]), tz=timezone.utc)
      bars.append(
          CandleBar(
              symbol=symbol,
              interval_minutes=1,
              timestamp_utc=ts_utc,
              open=Decimal(str(row[1])),
              high=Decimal(str(row[2])),
              low=Decimal(str(row[3])),
              close=Decimal(str(row[4])),
              volume=int(row[5]),
              source=self.provider_name,
          )
      )
    return bars

  def fetch_1m_candles(
      self, symbol: str, start_utc: datetime, end_utc: datetime, max_retries: int = 3
  ) -> list[CandleBar]:
    assert_safe_execution_mode()
    if not self.app_id or not self.access_token or "your_" in self.app_id:
      raise ProviderAuthenticationError("FYERS API credentials missing. Set FYERS_APP_ID and FYERS_ACCESS_TOKEN.")
    fyers_sym = f"NSE:{symbol}-EQ" if not symbol.startswith("NSE:") else symbol
    range_from = int(start_utc.timestamp())
    range_to = int(end_utc.timestamp())

    url = "https://api-t1.fyers.in/data/history"
    params = {
        "symbol": fyers_sym,
        "resolution": "1",
        "date_format": "0",
        "range_from": str(range_from),
        "range_to": str(range_to),
        "cont_flag": "1",
    }
    headers = {"Authorization": f"{self.app_id}:{self.access_token}"}

    for attempt in range(max_retries):
      try:
        with httpx.Client(timeout=10.0) as client:
          resp = client.get(url, params=params, headers=headers)
          if resp.status_code == 429:
            if attempt < max_retries - 1:
              time.sleep(1.0 * (2**attempt))
              continue
            raise ProviderDataError(f"FYERS rate limit (429) exhausted after {max_retries} attempts.")
          resp.raise_for_status()
          data = resp.json()
          if data.get("s") != "ok":
            raise ProviderDataError(f"FYERS API error: {data.get('message', data)}")
          return self.parse_fyers_response(symbol, data.get("candles", []))
      except httpx.HTTPError as e:
        if attempt == max_retries - 1:
          raise ProviderDataError(f"FYERS network failure after {max_retries} attempts: {e}") from e
        time.sleep(1.0 * (2**attempt))
    raise ProviderDataError(f"FYERS failed to fetch candles for {symbol} after {max_retries} attempts.")


class UpstoxV3DataProvider:
  """Read-only adapter for Upstox Developer API v3 Historical Candles (M0 Tertiary)."""

  provider_name = "UPSTOX_V3"

  def __init__(self, access_token: str | None = None):
    assert_safe_execution_mode()
    self.access_token = access_token or os.environ.get("UPSTOX_ACCESS_TOKEN")

  def parse_upstox_response(self, symbol: str, raw_candles: list[list]) -> list[CandleBar]:
    bars: list[CandleBar] = []
    for row in raw_candles:
      ts = datetime.fromisoformat(str(row[0]))
      if ts.tzinfo is None:
        ts = ts.replace(tzinfo=IST)
      ts_utc = ts.astimezone(timezone.utc)
      bars.append(
          CandleBar(
              symbol=symbol,
              interval_minutes=1,
              timestamp_utc=ts_utc,
              open=Decimal(str(row[1])),
              high=Decimal(str(row[2])),
              low=Decimal(str(row[3])),
              close=Decimal(str(row[4])),
              volume=int(row[5]),
              source=self.provider_name,
          )
      )
    return bars

  def fetch_1m_candles(
      self,
      symbol: str,
      start_utc: datetime,
      end_utc: datetime,
      instrument_key: str | None = None,
      max_retries: int = 3,
  ) -> list[CandleBar]:
    assert_safe_execution_mode()
    if not self.access_token or "your_" in self.access_token:
      raise ProviderAuthenticationError("Upstox credentials missing. Set UPSTOX_ACCESS_TOKEN.")
    key = instrument_key or f"NSE_EQ|{symbol}"
    from_date = start_utc.strftime("%Y-%m-%d")
    to_date = end_utc.strftime("%Y-%m-%d")

    url = f"https://api.upstox.com/v2/historical-candle/{key}/1minute/{to_date}/{from_date}"
    headers = {"Accept": "application/json", "Authorization": f"Bearer {self.access_token}"}

    for attempt in range(max_retries):
      try:
        with httpx.Client(timeout=10.0) as client:
          resp = client.get(url, headers=headers)
          if resp.status_code == 429:
            if attempt < max_retries - 1:
              time.sleep(0.5 * (2**attempt))
              continue
            raise ProviderDataError(f"Upstox rate limit (429) exhausted after {max_retries} attempts.")
          resp.raise_for_status()
          data = resp.json()
          return self.parse_upstox_response(symbol, data.get("data", {}).get("candles", []))
      except httpx.HTTPError as e:
        if attempt == max_retries - 1:
          raise ProviderDataError(f"Upstox network failure after {max_retries} attempts: {e}") from e
        time.sleep(0.5 * (2**attempt))
    raise ProviderDataError(f"Upstox failed to fetch candles for {symbol} after {max_retries} attempts.")


class LocalCsvDataProvider:
  """Local CSV reader for offline/deterministic 1-minute historical datasets."""

  provider_name = "LOCAL_CSV"

  def __init__(self, data_dir: str = "data/historical"):
    assert_safe_execution_mode()
    self.data_dir = data_dir

  def fetch_1m_candles(self, symbol: str, start_utc: datetime, end_utc: datetime) -> list[CandleBar]:
    import csv

    csv_path = os.path.join(self.data_dir, f"{symbol}_1m.csv")
    if not os.path.exists(csv_path):
      return []
    bars: list[CandleBar] = []
    with open(csv_path, "r", encoding="utf-8") as f:
      reader = csv.DictReader(f)
      for row in reader:
        ts = datetime.fromisoformat(row["timestamp_utc"])
        if ts.tzinfo is None:
          ts = ts.replace(tzinfo=timezone.utc)
        if start_utc <= ts <= end_utc:
          bars.append(
              CandleBar(
                  symbol=symbol,
                  interval_minutes=1,
                  timestamp_utc=ts,
                  open=Decimal(str(row["open"])),
                  high=Decimal(str(row["high"])),
                  low=Decimal(str(row["low"])),
                  close=Decimal(str(row["close"])),
                  volume=int(row["volume"]),
                  source="LOCAL_CSV",
              )
          )
    return bars


class YahooFinanceDataProvider:
  """Dependency-free Yahoo Finance v8 chart API provider for PAPER cloud mode only."""

  provider_name = "YFINANCE"
  BASE_URL = "https://query1.finance.yahoo.com/v8/finance/chart"
  SYMBOL_MAP: dict[str, str] = {
      "NIFTY": "^NSEI",
      "NIFTY50": "^NSEI",
      "BANKNIFTY": "^NSEBANK",
  }

  def __init__(self, timeout_sec: float = 10.0, min_interval_sec: float = 0.25):
    assert_paper_mode()
    self.timeout_sec = timeout_sec
    self._rate_limiter = _RateLimiter(min_interval_sec=min_interval_sec)

  @classmethod
  def to_yahoo_symbol(cls, symbol: str) -> str:
    sym = symbol.strip().upper()
    if sym in cls.SYMBOL_MAP:
      return cls.SYMBOL_MAP[sym]
    if sym.startswith("^") or sym.endswith((".NS", ".BO")):
      return sym
    return f"{sym}.NS"

  @staticmethod
  def parse_chart_response(
      symbol: str,
      payload: dict,
      start_utc: datetime,
      end_utc: datetime,
  ) -> list[CandleBar]:
    chart = payload.get("chart") or {}
    if chart.get("error"):
      raise ProviderDataError(f"Yahoo Finance API error for {symbol}: {chart['error']}")
    results = chart.get("result") or []
    if not results:
      return []
    entry = results[0] or {}
    timestamps = entry.get("timestamp") or []
    quotes = (entry.get("indicators") or {}).get("quote") or []
    if not timestamps or not quotes:
      return []
    quote = quotes[0] or {}
    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    volumes = quote.get("volume") or []

    bars: list[CandleBar] = []
    for idx, ts_raw in enumerate(timestamps):
      if ts_raw is None:
        continue
      try:
        o = opens[idx] if idx < len(opens) else None
        h = highs[idx] if idx < len(highs) else None
        l_val = lows[idx] if idx < len(lows) else None
        c = closes[idx] if idx < len(closes) else None
        v = volumes[idx] if idx < len(volumes) else 0
        if any(x is None for x in (o, h, l_val, c)):
          continue
        if not all(math.isfinite(float(x)) for x in (o, h, l_val, c)):
          continue
        ts = datetime.fromtimestamp(int(ts_raw), tz=timezone.utc)
        if not (start_utc <= ts <= end_utc):
          continue
        vol_int = int(v) if (v is not None and math.isfinite(float(v)) and float(v) >= 0) else 0
        bars.append(
            CandleBar(
                symbol=symbol,
                interval_minutes=1,
                timestamp_utc=ts,
                open=round_price(Decimal(str(o))),
                high=round_price(Decimal(str(h))),
                low=round_price(Decimal(str(l_val))),
                close=round_price(Decimal(str(c))),
                volume=vol_int,
                source="YFINANCE",
            )
        )
      except (TypeError, ValueError):
        continue

    bars.sort(key=lambda b: b.timestamp_utc)
    return bars

  def fetch_1m_candles(
      self,
      symbol: str,
      start_utc: datetime,
      end_utc: datetime,
  ) -> list[CandleBar]:
    assert_paper_mode()
    if is_live_mode_authorized():
      raise ProviderAuthenticationError("YahooFinanceDataProvider is forbidden in LIVE_CASH mode.")

    yahoo_sym = self.to_yahoo_symbol(symbol)
    url = f"{self.BASE_URL}/{yahoo_sym}"
    params = {"interval": "1m", "range": "1d"}
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
        ),
        "Accept": "application/json",
    }

    self._rate_limiter.wait()
    try:
      with httpx.Client(timeout=self.timeout_sec) as client:
        resp = client.get(url, params=params, headers=headers)
      if resp.status_code == 429:
        logger.warning("Yahoo Finance rate limited (429) for %s (%s)", symbol, yahoo_sym)
        raise ProviderDataError(f"Yahoo Finance rate limit (429) for {symbol}")
      if resp.status_code != 200:
        logger.warning(
            "Yahoo Finance HTTP %s for %s (%s): %s",
            resp.status_code,
            symbol,
            yahoo_sym,
            resp.text[:200],
        )
        raise ProviderDataError(f"Yahoo Finance HTTP {resp.status_code} for {symbol}")
      payload = resp.json()
    except httpx.HTTPError as exc:
      logger.warning("Yahoo Finance request failed for %s (%s): %s", symbol, yahoo_sym, exc)
      raise ProviderDataError(f"Yahoo Finance network error for {symbol}: {exc}") from exc

    return self.parse_chart_response(symbol, payload, start_utc, end_utc)


def get_data_provider(provider_name: str | None = None) -> MarketDataProvider:
  name = (provider_name or os.environ.get("ALPHATRADE_DATA_PROVIDER", "ANGEL_SMARTAPI")).upper()
  if name == "ANGEL_SMARTAPI":
    return AngelSmartAPIDataProvider()
  elif name == "FYERS_V3":
    return FyersV3DataProvider()
  elif name == "UPSTOX_V3":
    return UpstoxV3DataProvider()
  elif name == "LOCAL_CSV":
    return LocalCsvDataProvider()
  elif name == "YFINANCE":
    return YahooFinanceDataProvider()
  else:
    raise ValueError(f"Unknown market data provider: {provider_name}")
