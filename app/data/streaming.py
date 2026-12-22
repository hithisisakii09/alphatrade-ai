"""Real-Time Level-2 WebSocket Streaming & Market-by-Price (MBP) Engine (Milestone M26).

Conforms strictly to institutional market data standards:
1. Pure Decimal arithmetic with zero binary float drift.
2. Binary packet decoding for Angel One SmartAPI WebSocket 2.0 (LTP, Quote, 5-Depth SnapQuote).
3. In-memory thread-safe LiveOrderBook maintaining 5-depth Market-by-Price (MBP) ladders.
4. Microsecond latency tracking (p50, p95, p99) and packet throughput counters.
5. Strict fail-closed paper trading mode enforcement (assert_paper_mode()).
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import json
import struct
import threading
import logging
import time
from typing import Any, Callable

from app.core.clock import to_ist
from app.core.execution_guard import assert_safe_execution_mode
from app.core.money import round_price, to_decimal
from app.data.models import CandleBar
from app.market.microstructure import OrderBookDepth, OrderBookLevel


# Angel One SmartAPI WebSocket 2.0 Subscription Modes
SUBSCRIPTION_MODE_LTP = 1
SUBSCRIPTION_MODE_QUOTE = 2
SUBSCRIPTION_MODE_SNAPQUOTE = 3  # Full 5-Depth MBP Order Book

EXCHANGE_NSE_CM = 1  # NSE Cash Equities


@dataclass(frozen=True)
class StreamingTickPacket:
  """Structured market tick unpacked from raw binary WebSocket frames."""
  subscription_mode: int
  exchange_type: int
  token: str
  sequence_number: int
  exchange_timestamp_utc: datetime
  last_traded_price: Decimal
  last_traded_quantity: int
  average_traded_price: Decimal
  volume_traded_today: int
  total_buy_quantity: int
  total_sell_quantity: int
  open_price: Decimal
  high_price: Decimal
  low_price: Decimal
  close_price: Decimal
  bids: list[OrderBookLevel] = field(default_factory=list)
  asks: list[OrderBookLevel] = field(default_factory=list)

  def to_dict(self) -> dict[str, Any]:
    return {
        "subscription_mode": self.subscription_mode,
        "exchange_type": self.exchange_type,
        "token": self.token,
        "sequence_number": self.sequence_number,
        "exchange_timestamp_utc": self.exchange_timestamp_utc.isoformat(),
        "last_traded_price": str(self.last_traded_price),
        "last_traded_quantity": self.last_traded_quantity,
        "average_traded_price": str(self.average_traded_price),
        "volume_traded_today": self.volume_traded_today,
        "total_buy_quantity": self.total_buy_quantity,
        "total_sell_quantity": self.total_sell_quantity,
        "open_price": str(self.open_price),
        "high_price": str(self.high_price),
        "low_price": str(self.low_price),
        "close_price": str(self.close_price),
        "bids": [{"price": str(b.price), "quantity": b.quantity, "orders": b.orders_count} for b in self.bids],
        "asks": [{"price": str(a.price), "quantity": a.quantity, "orders": a.orders_count} for a in self.asks],
    }


class BinaryPacketParser:
  """Unpacks Angel One WebSocket 2.0 binary frames into StreamingTickPackets.
  
  Binary Layout (SnapQuote Mode 3):
    Header & Metadata (123 bytes):
      - mode: uint8 (1 byte)
      - exchange_type: uint8 (1 byte)
      - token: char[25] (25 bytes)
      - sequence_number: int64 (8 bytes)
      - exchange_timestamp_ms: int64 (8 bytes)
      - ltp_paise: int64 (8 bytes)
      - ltq: int64 (8 bytes)
      - atp_paise: int64 (8 bytes)
      - volume: int64 (8 bytes)
      - total_buy_qty: int64 (8 bytes)
      - total_sell_qty: int64 (8 bytes)
      - open_paise: int64 (8 bytes)
      - high_paise: int64 (8 bytes)
      - low_paise: int64 (8 bytes)
      - close_paise: int64 (8 bytes)
    Depth Ladders (200 bytes):
      - 10 entries (5 bids followed by 5 asks)
      - Each entry: flag (int16), quantity (int64), price_paise (int64), order_count (int16) -> 20 bytes
  """

  LTP_FORMAT = "<BB25sqqq"
  LTP_SIZE = struct.calcsize(LTP_FORMAT)  # 51 bytes

  HEADER_FORMAT = "<BB25sqqqqqqddqqqq"
  HEADER_SIZE = struct.calcsize(HEADER_FORMAT)  # 123 bytes

  DEPTH_ENTRY_FORMAT = "<hqqh"
  DEPTH_ENTRY_SIZE = struct.calcsize(DEPTH_ENTRY_FORMAT)  # 20 bytes
  SNAPQUOTE_DEPTH_OFFSET = 147  # 123B header + 24B (LTT, OI, OI change%) in Angel SnapQuote
  SNAPQUOTE_MIN_SIZE = SNAPQUOTE_DEPTH_OFFSET + (10 * DEPTH_ENTRY_SIZE)  # 347 bytes
  MAX_REASONABLE_DEPTH_PRICE = Decimal("1000000.00")

  @classmethod
  def parse_packet(cls, buffer: bytes) -> StreamingTickPacket:
    """Parses binary buffer into a StreamingTickPacket, dispatching by buffer[0] subscription mode."""
    assert_safe_execution_mode()
    if len(buffer) < cls.LTP_SIZE:
      raise ValueError(f"Buffer too short for binary tick header: {len(buffer)} < {cls.LTP_SIZE}")

    def _paise_to_decimal(val_paise: int) -> Decimal:
      return round_price(Decimal(val_paise) / Decimal("100"))

    sub_mode = buffer[0]
    if sub_mode == SUBSCRIPTION_MODE_LTP and len(buffer) < cls.HEADER_SIZE:
      mode, exch, token_bytes, seq, ts_ms, ltp_p = struct.unpack_from(cls.LTP_FORMAT, buffer, 0)
      token = token_bytes.decode("ascii", errors="ignore").rstrip("\x00").strip()
      ts_utc = datetime.fromtimestamp(ts_ms / 1000.0, timezone.utc)
      ltp = _paise_to_decimal(ltp_p)
      return StreamingTickPacket(
          subscription_mode=mode,
          exchange_type=exch,
          token=token,
          sequence_number=seq,
          exchange_timestamp_utc=ts_utc,
          last_traded_price=ltp,
          last_traded_quantity=0,
          average_traded_price=ltp,
          volume_traded_today=0,
          total_buy_quantity=0,
          total_sell_quantity=0,
          open_price=ltp,
          high_price=ltp,
          low_price=ltp,
          close_price=ltp,
          bids=[],
          asks=[],
      )

    if len(buffer) < cls.HEADER_SIZE:
      raise ValueError(f"Buffer too short for binary tick header: {len(buffer)} < {cls.HEADER_SIZE}")

    (
        mode,
        exch,
        token_bytes,
        seq,
        ts_ms,
        ltp_p,
        ltq,
        atp_p,
        vol,
        tot_buy_f,
        tot_sell_f,
        open_p,
        high_p,
        low_p,
        close_p,
    ) = struct.unpack_from(cls.HEADER_FORMAT, buffer, 0)

    token = token_bytes.decode("ascii", errors="ignore").rstrip("\x00").strip()
    ts_utc = datetime.fromtimestamp(ts_ms / 1000.0, timezone.utc)

    tot_buy = int(tot_buy_f) if (tot_buy_f == tot_buy_f and abs(tot_buy_f) != float("inf")) else 0
    tot_sell = int(tot_sell_f) if (tot_sell_f == tot_sell_f and abs(tot_sell_f) != float("inf")) else 0

    ltp = _paise_to_decimal(ltp_p)
    atp = _paise_to_decimal(atp_p)
    open_p_dec = _paise_to_decimal(open_p)
    high_p_dec = _paise_to_decimal(high_p)
    low_p_dec = _paise_to_decimal(low_p)
    close_p_dec = _paise_to_decimal(close_p)

    bids: list[OrderBookLevel] = []
    asks: list[OrderBookLevel] = []

    # Parse 5-depth ladders if mode is SnapQuote (Mode 3)
    if mode == SUBSCRIPTION_MODE_SNAPQUOTE and len(buffer) >= cls.SNAPQUOTE_MIN_SIZE:
      offset = cls.SNAPQUOTE_DEPTH_OFFSET
    elif mode == SUBSCRIPTION_MODE_SNAPQUOTE and len(buffer) >= (cls.HEADER_SIZE + (10 * cls.DEPTH_ENTRY_SIZE)):
      offset = cls.HEADER_SIZE
    else:
      offset = None

    if offset is not None:
      for i in range(10):
        flag, depth_qty, depth_price_p, ord_cnt = struct.unpack_from(cls.DEPTH_ENTRY_FORMAT, buffer, offset)
        offset += cls.DEPTH_ENTRY_SIZE
        if depth_qty <= 0 or depth_price_p <= 0:
          continue

        price_dec = _paise_to_decimal(depth_price_p)
        if price_dec <= Decimal("0.00") or price_dec > cls.MAX_REASONABLE_DEPTH_PRICE:
          continue

        lvl = OrderBookLevel(price=price_dec, quantity=depth_qty, orders_count=ord_cnt)
        if i < 5:
          if flag == 1:
            bids.append(lvl)
        else:
          if flag in (0, 2):
            asks.append(lvl)

      if bids and asks and max(b.price for b in bids) >= min(a.price for a in asks):
        bids.clear()
        asks.clear()

    return StreamingTickPacket(
        subscription_mode=mode,
        exchange_type=exch,
        token=token,
        sequence_number=seq,
        exchange_timestamp_utc=ts_utc,
        last_traded_price=ltp,
        last_traded_quantity=ltq,
        average_traded_price=atp,
        volume_traded_today=vol,
        total_buy_quantity=tot_buy,
        total_sell_quantity=tot_sell,
        open_price=open_p_dec,
        high_price=high_p_dec,
        low_price=low_p_dec,
        close_price=close_p_dec,
        bids=bids,
        asks=asks,
    )

  @classmethod
  def encode_packet(cls, packet: StreamingTickPacket) -> bytes:
    """Encodes a StreamingTickPacket into binary struct for testing and replay simulation."""
    assert_safe_execution_mode()
    token_bytes = packet.token.encode("ascii")[:25].ljust(25, b"\x00")
    ts_ms = int(packet.exchange_timestamp_utc.timestamp() * 1000)

    def _dec_to_paise(d: Decimal) -> int:
      return int((to_decimal(d) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    header_bytes = struct.pack(
        cls.HEADER_FORMAT,
        packet.subscription_mode,
        packet.exchange_type,
        token_bytes,
        packet.sequence_number,
        ts_ms,
        _dec_to_paise(packet.last_traded_price),
        packet.last_traded_quantity,
        _dec_to_paise(packet.average_traded_price),
        packet.volume_traded_today,
        float(packet.total_buy_quantity),
        float(packet.total_sell_quantity),
        _dec_to_paise(packet.open_price),
        _dec_to_paise(packet.high_price),
        _dec_to_paise(packet.low_price),
        _dec_to_paise(packet.close_price),
    )

    if packet.subscription_mode != SUBSCRIPTION_MODE_SNAPQUOTE:
      return header_bytes

    # 5 bids and 5 asks
    depth_bytes = bytearray()
    for i in range(5):
      if i < len(packet.bids):
        b = packet.bids[i]
        depth_bytes.extend(struct.pack(cls.DEPTH_ENTRY_FORMAT, 1, b.quantity, _dec_to_paise(b.price), b.orders_count))
      else:
        depth_bytes.extend(struct.pack(cls.DEPTH_ENTRY_FORMAT, 1, 0, 0, 0))

    for i in range(5):
      if i < len(packet.asks):
        a = packet.asks[i]
        depth_bytes.extend(struct.pack(cls.DEPTH_ENTRY_FORMAT, 2, a.quantity, _dec_to_paise(a.price), a.orders_count))
      else:
        depth_bytes.extend(struct.pack(cls.DEPTH_ENTRY_FORMAT, 2, 0, 0, 0))

    return header_bytes + bytes(depth_bytes)


class LiveOrderBook:
  """Thread-safe live Market-by-Price (MBP) book maintained per instrument token."""

  def __init__(self, symbol: str, token: str):
    assert_safe_execution_mode()
    self.symbol = symbol
    self.token = token
    self._lock = threading.Lock()
    self.last_updated_utc: datetime = datetime.now(timezone.utc)
    self.last_price: Decimal = Decimal("0.00")
    self.last_quantity: int = 0
    self.volume_today: int = 0
    self.bids: list[OrderBookLevel] = []
    self.asks: list[OrderBookLevel] = []

  def update_from_tick(self, tick: StreamingTickPacket) -> None:
    """Updates order book state atomically from an incoming tick."""
    with self._lock:
      self.last_updated_utc = tick.exchange_timestamp_utc
      self.last_price = tick.last_traded_price
      self.last_quantity = tick.last_traded_quantity
      self.volume_today = tick.volume_traded_today

      if tick.bids and tick.asks:
        best_bid = max(b.price for b in tick.bids)
        best_ask = min(a.price for a in tick.asks)
        if best_bid >= best_ask:
          return
      if tick.bids:
        # Sort descending by price
        self.bids = sorted(tick.bids, key=lambda x: x.price, reverse=True)[:5]
      if tick.asks:
        # Sort ascending by price
        self.asks = sorted(tick.asks, key=lambda x: x.price)[:5]

  def get_snapshot(self) -> OrderBookDepth:
    """Extracts a thread-safe OrderBookDepth model compatible with M25 microstructure."""
    with self._lock:
      return OrderBookDepth(
          symbol=self.symbol,
          timestamp_utc=self.last_updated_utc,
          bids=list(self.bids),
          asks=list(self.asks),
      )

  def to_dict(self) -> dict[str, Any]:
    with self._lock:
      return {
          "symbol": self.symbol,
          "token": self.token,
          "last_updated_utc": self.last_updated_utc.isoformat(),
          "last_price": str(self.last_price),
          "last_quantity": self.last_quantity,
          "volume_today": self.volume_today,
          "best_bid": str(self.bids[0].price) if self.bids else "0.00",
          "best_ask": str(self.asks[0].price) if self.asks else "0.00",
          "bids": [{"price": str(b.price), "quantity": b.quantity, "orders": b.orders_count} for b in self.bids],
          "asks": [{"price": str(a.price), "quantity": a.quantity, "orders": a.orders_count} for a in self.asks],
      }


@dataclass
class _ActiveMinuteBucket:
  symbol: str
  minute_ts: datetime
  open: Decimal
  high: Decimal
  low: Decimal
  close: Decimal
  volume: int = 0


class LiveBarAggregator:
  """Thread-safe 1-minute UTC OHLCV bar builder from live WebSocket ticks."""

  def __init__(self, source: str = "ANGEL_WS"):
    self.source = source
    self._lock = threading.Lock()
    self._active: dict[str, _ActiveMinuteBucket] = {}
    self._last_completed_minute: dict[str, datetime] = {}
    self._last_seq: dict[str, int] = {}
    self._last_tick_ts: dict[str, datetime] = {}
    self._last_cum_volume: dict[str, int] = {}

  def process_tick(self, symbol: str, tick: StreamingTickPacket) -> CandleBar | None:
    """Ingests a tick and returns a completed CandleBar when the minute rolls over."""
    sym = symbol.strip().upper()
    price = round_price(tick.last_traded_price)
    if price <= Decimal("0.00"):
      return None

    tick_ts = tick.exchange_timestamp_utc
    if tick_ts.tzinfo is None:
      tick_ts = tick_ts.replace(tzinfo=timezone.utc)
    else:
      tick_ts = tick_ts.astimezone(timezone.utc)
    minute_ts = tick_ts.replace(second=0, microsecond=0)

    with self._lock:
      last_done = self._last_completed_minute.get(sym)
      if last_done is not None and minute_ts <= last_done:
        return None

      prev_ts = self._last_tick_ts.get(sym)
      if prev_ts is not None and tick_ts < prev_ts:
        return None

      seq = int(tick.sequence_number or 0)
      prev_seq = self._last_seq.get(sym, 0)
      if seq > 0 and prev_seq > 0 and seq <= prev_seq and prev_ts is not None and tick_ts == prev_ts:
        return None

      if seq > 0:
        self._last_seq[sym] = seq
      self._last_tick_ts[sym] = tick_ts

      # Compute exact per-tick volume delta from cumulative volume_traded_today
      cum_vol = int(tick.volume_traded_today or 0)
      if cum_vol > 0:
        prev_cum = self._last_cum_volume.get(sym)
        if prev_cum is None:
          vol_delta = max(0, int(tick.last_traded_quantity or 0))
        elif cum_vol >= prev_cum:
          vol_delta = cum_vol - prev_cum
        else:
          vol_delta = cum_vol
        self._last_cum_volume[sym] = cum_vol
      else:
        vol_delta = max(0, int(tick.last_traded_quantity or 0))

      bucket = self._active.get(sym)
      completed: CandleBar | None = None
      if bucket is None:
        self._active[sym] = _ActiveMinuteBucket(
            symbol=sym,
            minute_ts=minute_ts,
            open=price,
            high=price,
            low=price,
            close=price,
            volume=vol_delta,
        )
      elif minute_ts > bucket.minute_ts:
        completed = CandleBar(
            symbol=sym,
            timestamp_utc=bucket.minute_ts,
            open=bucket.open,
            high=bucket.high,
            low=bucket.low,
            close=bucket.close,
            volume=bucket.volume,
            interval_minutes=1,
            source=self.source,
        )
        self._last_completed_minute[sym] = bucket.minute_ts
        self._active[sym] = _ActiveMinuteBucket(
            symbol=sym,
            minute_ts=minute_ts,
            open=price,
            high=price,
            low=price,
            close=price,
            volume=vol_delta,
        )
      else:
        if price > bucket.high:
          bucket.high = price
        if price < bucket.low:
          bucket.low = price
        bucket.close = price
        bucket.volume += vol_delta

      return completed

  def flush_stale_buckets(
      self,
      now_utc: datetime | None = None,
      symbol: str | None = None,
  ) -> list[CandleBar]:
    """Finalizes active minute buckets whose minute has already elapsed (optionally for one symbol)."""
    ts = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    current_minute = ts.replace(second=0, microsecond=0)
    target_sym = symbol.strip().upper() if symbol else None
    flushed: list[CandleBar] = []
    with self._lock:
      for sym in list(self._active.keys()):
        if target_sym is not None and sym != target_sym:
          continue
        bucket = self._active[sym]
        if bucket.minute_ts < current_minute:
          flushed.append(CandleBar(
              symbol=sym,
              timestamp_utc=bucket.minute_ts,
              open=bucket.open,
              high=bucket.high,
              low=bucket.low,
              close=bucket.close,
              volume=bucket.volume,
              interval_minutes=1,
              source=self.source,
          ))
          self._last_completed_minute[sym] = bucket.minute_ts
          del self._active[sym]
    return flushed

  def get_last_tick_utc(self, symbol: str) -> datetime | None:
    with self._lock:
      return self._last_tick_ts.get(symbol.strip().upper())

  def is_symbol_fresh(self, symbol: str, now_utc: datetime | None = None, max_lag_seconds: float = 90.0) -> bool:
    ts = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    last_ts = self.get_last_tick_utc(symbol)
    if last_ts is None:
      return False
    return (ts - last_ts).total_seconds() <= max_lag_seconds


class StreamingFeedHandler:
  """High-throughput WebSocket streaming feed handler managing live subscriptions."""

  def __init__(self):
    assert_safe_execution_mode()
    self.books: dict[str, LiveOrderBook] = {}  # token -> LiveOrderBook
    self.token_to_symbol: dict[str, str] = {}
    self.symbol_to_token: dict[str, str] = {}
    self.callbacks: list[Callable[[StreamingTickPacket, OrderBookDepth], None]] = []
    self.bar_aggregator = LiveBarAggregator()
    self.on_bar_completed: Callable[[CandleBar], None] | None = None

    # Operational telemetry
    self.is_connected: bool = True
    self.ws_connected: bool = False
    self.reconnect_count: int = 0
    self.last_tick_utc: datetime | None = None
    self.last_tick_by_symbol: dict[str, datetime] = {}
    self.total_frames_processed: int = 0
    self.total_bytes_processed: int = 0
    self.dropped_frames: int = 0
    self.start_time: float = time.time()
    self._latencies_ms: list[float] = []
    self._lock = threading.Lock()

  def register_instrument(self, symbol: str, token: str) -> None:
    """Registers an instrument token for live tracking."""
    sym = symbol.strip().upper()
    tok = str(token).strip()
    with self._lock:
      self.token_to_symbol[tok] = sym
      self.symbol_to_token[sym] = tok
      if tok not in self.books:
        self.books[tok] = LiveOrderBook(symbol=sym, token=tok)

  def add_tick_callback(self, cb: Callable[[StreamingTickPacket, OrderBookDepth], None]) -> None:
    """Registers an asynchronous callback to receive real-time tick and depth events."""
    with self._lock:
      self.callbacks.append(cb)

  def handle_binary_frame(self, frame_bytes: bytes, arrival_time: float | None = None) -> StreamingTickPacket:
    """Parses binary frame, updates local order book, aggregates 1m bars, and dispatches callbacks."""
    t_start = arrival_time or time.time()
    packet = BinaryPacketParser.parse_packet(frame_bytes)
    completed_bar: CandleBar | None = None
    bar_cb: Callable[[CandleBar], None] | None = None

    with self._lock:
      self.total_frames_processed += 1
      self.total_bytes_processed += len(frame_bytes)

      book = self.books.get(packet.token)
      if not book:
        self.dropped_frames += 1
        return packet

      book.update_from_tick(packet)
      depth_snapshot = book.get_snapshot()
      self.last_tick_utc = packet.exchange_timestamp_utc
      self.last_tick_by_symbol[book.symbol] = packet.exchange_timestamp_utc
      callbacks_snapshot = list(self.callbacks)
      bar_cb = self.on_bar_completed
      completed_bar = self.bar_aggregator.process_tick(book.symbol, packet)

      # Profile processing latency (ms)
      latency_ms = (time.time() - t_start) * 1000.0
      self._latencies_ms.append(latency_ms)
      if len(self._latencies_ms) > 10000:
        self._latencies_ms = self._latencies_ms[-5000:]

    if completed_bar is not None and bar_cb is not None:
      try:
        bar_cb(completed_bar)
      except Exception:
        logging.getLogger(__name__).warning("Completed bar callback failed", exc_info=True)

    # Dispatch callbacks outside lock using thread-safe snapshot
    for cb in callbacks_snapshot:
      try:
        cb(packet, depth_snapshot)
      except Exception:
        logging.getLogger(__name__).warning("Streaming callback failed")

    return packet

  def get_telemetry(self) -> dict[str, Any]:
    """Returns streaming throughput and latency diagnostics."""
    with self._lock:
      elapsed = max(0.001, time.time() - self.start_time)
      fps = float(self.total_frames_processed) / elapsed

      if self._latencies_ms:
        sorted_l = sorted(self._latencies_ms)
        n = len(sorted_l)
        p50 = sorted_l[int(n * 0.50)]
        p95 = sorted_l[min(n - 1, int(n * 0.95))]
        p99 = sorted_l[min(n - 1, int(n * 0.99))]
      else:
        p50 = p95 = p99 = 0.0

      last_tick_iso = self.last_tick_utc.isoformat() if self.last_tick_utc else None
      last_tick_ist = to_ist(self.last_tick_utc).isoformat() if self.last_tick_utc else None
      return {
          "is_connected": self.is_connected,
          "ws_connected": self.ws_connected,
          "reconnect_count": self.reconnect_count,
          "subscribed_instruments_count": len(self.books),
          "subscribed_symbols": list(self.symbol_to_token.keys()),
          "total_frames_processed": self.total_frames_processed,
          "total_bytes_processed": self.total_bytes_processed,
          "throughput_frames_per_sec": round(fps, 2),
          "dropped_frames": self.dropped_frames,
          "last_tick_utc": last_tick_iso,
          "last_tick_ist": last_tick_ist,
          "latency_p50_ms": round(p50, 4),
          "latency_p95_ms": round(p95, 4),
          "latency_p99_ms": round(p99, 4),
          "timestamp_utc": datetime.now(timezone.utc).isoformat(),
      }


class AngelSmartWebSocketClient:
  """Background Angel SmartAPI WebSocket v2 client streaming binary ticks into StreamingFeedHandler."""

  WS_URL = "wss://smartapisocket.angelone.in/smart-stream"

  def __init__(
      self,
      handler: StreamingFeedHandler,
      api_key: str,
      client_code: str,
      jwt_token: str,
      feed_token: str,
      mode: int = SUBSCRIPTION_MODE_SNAPQUOTE,
  ):
    self.handler = handler
    self.api_key = api_key
    self.client_code = client_code
    self.jwt_token = jwt_token
    self.feed_token = feed_token
    self.mode = mode
    self._stop_event = threading.Event()
    self._thread: threading.Thread | None = None
    self._logger = logging.getLogger(__name__)

  @property
  def is_running(self) -> bool:
    return self._thread is not None and self._thread.is_alive() and not self._stop_event.is_set()

  def start(self) -> None:
    if self.is_running:
      return
    self._stop_event.clear()
    self._thread = threading.Thread(target=self._run_loop, name="angel-ws-stream", daemon=True)
    self._thread.start()

  def stop(self) -> None:
    self._stop_event.set()
    self.handler.ws_connected = False
    if self._thread is not None and self._thread.is_alive():
      self._thread.join(timeout=2.0)

  def build_subscribe_payload(self) -> str:
    tokens = list(self.handler.token_to_symbol.keys())
    return json.dumps({
        "correlationID": "alphatrade_ws_1",
        "action": 1,
        "params": {
            "mode": self.mode,
            "tokenList": [{"exchangeType": EXCHANGE_NSE_CM, "tokens": tokens}],
        },
    })

  def _run_loop(self) -> None:
    from websockets.sync.client import connect

    backoff = 1.0
    while not self._stop_event.is_set():
      auth = self.jwt_token if self.jwt_token.startswith("Bearer ") else f"Bearer {self.jwt_token}"
      headers = {
          "Authorization": auth,
          "x-api-key": self.api_key,
          "x-client-code": self.client_code,
          "x-feed-token": self.feed_token,
      }
      try:
        with connect(
            self.WS_URL,
            additional_headers=headers,
            open_timeout=10.0,
            close_timeout=2.0,
            ping_interval=None,
            ping_timeout=None,
        ) as ws:
          self.handler.ws_connected = True
          backoff = 1.0
          if self.handler.token_to_symbol:
            ws.send(self.build_subscribe_payload())
          last_ping = time.monotonic()
          while not self._stop_event.is_set():
            try:
              msg = ws.recv(timeout=5.0)
              if isinstance(msg, bytes):
                self.handler.handle_binary_frame(msg)
              elif isinstance(msg, str):
                # Angel sends text "pong" heartbeat replies; ignore cleanly.
                pass
            except TimeoutError:
              pass
            if time.monotonic() - last_ping >= 25.0:
              ws.send("ping")
              last_ping = time.monotonic()
      except Exception as exc:
        self.handler.ws_connected = False
        if self._stop_event.is_set():
          break
        self.handler.reconnect_count += 1
        self._logger.warning("[%s] Angel WS disconnected (%s); reconnecting in %.1fs", datetime.now(timezone.utc).isoformat(), exc, backoff)
        self._stop_event.wait(backoff)
        backoff = min(30.0, backoff * 2.0)
      else:
        self.handler.ws_connected = False
