"""Unit tests for WebSocket live 1m OHLCV bar builder, auto-subscription, and REST fallback."""
from __future__ import annotations

import struct
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

from fastapi.testclient import TestClient

from app.api import market as market_api
from app.core.config import load_app_config
from app.core.database import MarketCandleRecord, PositionRecord
from app.core.universe import NANO_5K_SYMBOLS
from app.data.models import CandleBar
from app.data.streaming import (
    EXCHANGE_NSE_CM,
    SUBSCRIPTION_MODE_SNAPQUOTE,
    AngelSmartWebSocketClient,
    BinaryPacketParser,
    LiveBarAggregator,
    OrderBookLevel,
    StreamingFeedHandler,
    StreamingTickPacket,
)
from app.main import app
from app.services.daily_runner import ScheduledDailyRunner
from app.services.runner_equity import ensure_websocket_streaming, persist_completed_ws_bar, prefetch_incremental_bars


def _make_tick(
    token: str,
    ts_utc: datetime,
    ltp: str,
    ltq: int = 10,
    vol_today: int = 0,
    seq: int = 1,
) -> StreamingTickPacket:
  p = Decimal(ltp)
  return StreamingTickPacket(
      subscription_mode=SUBSCRIPTION_MODE_SNAPQUOTE,
      exchange_type=EXCHANGE_NSE_CM,
      token=token,
      sequence_number=seq,
      exchange_timestamp_utc=ts_utc,
      last_traded_price=p,
      last_traded_quantity=ltq,
      average_traded_price=p,
      volume_traded_today=vol_today,
      total_buy_quantity=100,
      total_sell_quantity=100,
      open_price=p,
      high_price=p,
      low_price=p,
      close_price=p,
  )


def test_tick_to_1m_bar_ohlcv_aggregation_across_minute_rollovers():
  agg = LiveBarAggregator()
  t0 = datetime(2026, 12, 21, 5, 0, 5, tzinfo=timezone.utc)
  assert agg.process_tick("TATASTEEL", _make_tick("3499", t0, "161.00", ltq=10, vol_today=1000, seq=1)) is None
  assert agg.process_tick("TATASTEEL", _make_tick("3499", t0 + timedelta(seconds=15), "162.50", ltq=25, vol_today=1025, seq=2)) is None
  assert agg.process_tick("TATASTEEL", _make_tick("3499", t0 + timedelta(seconds=30), "160.25", ltq=15, vol_today=1040, seq=3)) is None
  assert agg.process_tick("TATASTEEL", _make_tick("3499", t0 + timedelta(seconds=50), "161.80", ltq=20, vol_today=1060, seq=4)) is None

  # Next minute triggers rollover and emits completed 05:00 bar
  bar = agg.process_tick("TATASTEEL", _make_tick("3499", t0 + timedelta(minutes=1), "162.00", ltq=30, vol_today=1090, seq=5))
  assert bar is not None
  assert bar.symbol == "TATASTEEL"
  assert bar.timestamp_utc == datetime(2026, 12, 21, 5, 0, 0, tzinfo=timezone.utc)
  assert bar.open == Decimal("161.00")
  assert bar.high == Decimal("162.50")
  assert bar.low == Decimal("160.25")
  assert bar.close == Decimal("161.80")
  assert bar.volume == 70  # 10 (initial ltq) + 25 + 15 + 20


def test_duplicate_out_of_order_ticks_and_volume_delta_math():
  agg = LiveBarAggregator()
  t0 = datetime(2026, 12, 21, 5, 1, 10, tzinfo=timezone.utc)
  agg.process_tick("NTPC", _make_tick("11630", t0, "310.00", ltq=5, vol_today=5000, seq=10))
  # Out-of-order earlier timestamp ignored
  assert agg.process_tick("NTPC", _make_tick("11630", t0 - timedelta(seconds=5), "999.00", ltq=50, vol_today=4900, seq=9)) is None
  # Duplicate seq at same timestamp ignored
  assert agg.process_tick("NTPC", _make_tick("11630", t0, "999.00", ltq=50, vol_today=5000, seq=10)) is None
  # Next valid tick with volume delta = 5150 - 5000 = 150
  agg.process_tick("NTPC", _make_tick("11630", t0 + timedelta(seconds=20), "311.50", ltq=150, vol_today=5150, seq=11))

  flushed = agg.flush_stale_buckets(t0 + timedelta(minutes=1, seconds=5))
  assert len(flushed) == 1
  assert flushed[0].high == Decimal("311.50")
  assert flushed[0].volume == 155  # 5 + 150


def test_auto_subscription_includes_nano_5k_nifty_and_open_positions(tmp_path):
  db_url = f"sqlite:///{tmp_path / 'ws_sub.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)
  runner.options_engine = MagicMock(orb_formed=True)
  runner.streaming_handler = StreamingFeedHandler()

  now = datetime.now(timezone.utc)
  with runner.SessionLocal() as db:
    db.add(
        PositionRecord(
            position_id="POS_OPEN_TATAMOTORS",
            symbol="TATAMOTORS",
            session_date="2026-12-21",
            status="OPEN",
            quantity=5,
            entry_price=Decimal("250.00"),
            initial_stop_price=Decimal("237.50"),
            current_stop_price=Decimal("237.50"),
            trailing_activation_price=Decimal("257.50"),
            trailing_drop_pct=Decimal("0.0150"),
            highest_price_since_entry=Decimal("250.00"),
            exit_reason=None,
            opened_at_utc=now,
        )
    )
    db.commit()
    registered = ensure_websocket_streaming(runner, db=db, connect_client=False)

  for sym in NANO_5K_SYMBOLS:
    assert sym in registered
  assert "NIFTY" in registered
  assert "TATAMOTORS" in registered
  telem = runner.streaming_handler.get_telemetry()
  assert telem["subscribed_instruments_count"] == len(set(registered))
  assert runner.streaming_handler.symbol_to_token["NIFTY"] == "99926000"


def test_intraday_skips_rest_when_ws_fresh_and_falls_back_when_disconnected(tmp_path):
  db_url = f"sqlite:///{tmp_path / 'ws_fallback.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)
  runner.options_engine = MagicMock(orb_formed=True)
  runner.streaming_handler = StreamingFeedHandler()
  runner.streaming_handler.register_instrument("TATASTEEL", "3499")

  mock_provider = MagicMock()
  mock_provider.provider_name = "ANGEL_SMARTAPI"
  mock_provider.fetch_1m_candles.return_value = []
  runner.provider = mock_provider

  ts = datetime(2026, 12, 21, 5, 2, 10, tzinfo=timezone.utc)
  prev_bar = CandleBar(
      symbol="TATASTEEL",
      timestamp_utc=datetime(2026, 12, 21, 5, 0, 0, tzinfo=timezone.utc),
      open=Decimal("161.00"),
      high=Decimal("161.50"),
      low=Decimal("160.90"),
      close=Decimal("161.20"),
      volume=100,
      interval_minutes=1,
      source="ANGEL_WS",
  )
  runner.candle_cache.update_bars("TATASTEEL", [prev_bar])

  # Fresh WS tick at 05:01:50 (< 90s lag) + ws_connected=True -> MUST skip REST getCandleData
  runner.streaming_handler.ws_connected = True
  runner.streaming_handler.bar_aggregator.process_tick(
      "TATASTEEL",
      _make_tick("3499", datetime(2026, 12, 21, 5, 1, 50, tzinfo=timezone.utc), "161.30", ltq=20, vol_today=120, seq=1),
  )

  with runner.SessionLocal() as db:
    prefetch_incremental_bars(runner, db, ["TATASTEEL"], ts, ts)
  assert mock_provider.fetch_1m_candles.call_count == 0

  # WS disconnected -> falls back gracefully to REST getCandleData
  runner.streaming_handler.ws_connected = False
  with runner.SessionLocal() as db:
    prefetch_incremental_bars(runner, db, ["TATASTEEL"], ts + timedelta(minutes=2), ts + timedelta(minutes=2))
  assert mock_provider.fetch_1m_candles.call_count == 1


def test_angel_ws_disables_rfc6455_ping_and_handles_pong():
  handler = StreamingFeedHandler()
  handler.register_instrument("TATASTEEL", "3499")
  client = AngelSmartWebSocketClient(
      handler=handler,
      api_key="k",
      client_code="C1",
      jwt_token="jwt",
      feed_token="feed",
  )

  connect_calls: list[dict] = []
  sent_msgs: list[str] = []

  class FakeWS:
    def __init__(self):
      self._calls = 0

    def __enter__(self):
      return self

    def __exit__(self, exc_type, exc, tb):
      return False

    def send(self, msg):
      sent_msgs.append(msg)

    def recv(self, timeout=5.0):
      self._calls += 1
      if self._calls == 1:
        return "pong"
      client._stop_event.set()
      raise TimeoutError()

  def fake_connect(url, **kwargs):
    connect_calls.append(kwargs)
    return FakeWS()

  with patch("websockets.sync.client.connect", side_effect=fake_connect):
    client._run_loop()

  assert len(connect_calls) == 1
  assert connect_calls[0]["ping_interval"] is None
  assert connect_calls[0]["ping_timeout"] is None
  assert handler.reconnect_count == 0
  assert len(sent_msgs) >= 1  # initial subscribe payload


def test_snapquote_mode3_l2_offset_and_depth_endpoint_guards_crossed_book():
  # Build a 379-byte Angel SnapQuote (123B header + 24B LTT/OI/OI_chg + 200B best_5 + 32B extra)
  ts_ms = int(datetime(2026, 12, 21, 5, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
  header = struct.pack(
      BinaryPacketParser.HEADER_FORMAT,
      SUBSCRIPTION_MODE_SNAPQUOTE,
      EXCHANGE_NSE_CM,
      b"3499".ljust(25, b"\x00"),
      1,
      ts_ms,
      16050,
      10,
      16040,
      1000,
      500.0,
      500.0,
      16000,
      16100,
      15950,
      16020,
  )
  # 24B LTT/OI/OI_chg (would look astronomical if misread as price_paise)
  mid_24 = struct.pack("<qqq", 1797843600000, 999999999999, 123456)
  depth = bytearray()
  # 5 buy entries (flag=1) at 160.45..160.25
  for i in range(5):
    depth.extend(struct.pack(BinaryPacketParser.DEPTH_ENTRY_FORMAT, 1, 100 + i, 16045 - i * 5, 2))
  # 5 sell entries (flag=0) at 160.55..160.75
  for i in range(5):
    depth.extend(struct.pack(BinaryPacketParser.DEPTH_ENTRY_FORMAT, 0, 200 + i, 16055 + i * 5, 3))
  trailer_32 = b"\x00" * 32
  pkt = BinaryPacketParser.parse_packet(header + mid_24 + bytes(depth) + trailer_32)
  assert len(pkt.bids) == 5
  assert len(pkt.asks) == 5
  assert pkt.bids[0].price == Decimal("160.45")
  assert pkt.asks[0].price == Decimal("160.55")
  assert pkt.bids[0].price < pkt.asks[0].price

  # Verify GET /market/depth/{symbol} returns 200 UNAVAILABLE instead of 500 when book is empty/crossed
  orig_handler = market_api._streaming_handler
  test_handler = StreamingFeedHandler()
  test_handler.register_instrument("TATASTEEL", "3499")
  book = test_handler.books["3499"]
  book.bids = [OrderBookLevel(price=Decimal("170.00"), quantity=10, orders_count=1)]
  book.asks = [OrderBookLevel(price=Decimal("160.00"), quantity=10, orders_count=1)]
  market_api._streaming_handler = test_handler
  try:
    with TestClient(app) as tc:
      resp = tc.get("/market/depth/TATASTEEL", headers={"X-API-Key": "alphatrade_dev_key"})
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "UNAVAILABLE"
    assert body["microstructure"] is None
  finally:
    market_api._streaming_handler = orig_handler


def test_post_close_ws_bars_not_persisted(tmp_path):
  db_url = f"sqlite:///{tmp_path / 'ws_post_close.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)

  def _bar_at(utc_h: int, utc_m: int) -> CandleBar:
    return CandleBar(
        symbol="TATASTEEL",
        timestamp_utc=datetime(2026, 12, 21, utc_h, utc_m, 0, tzinfo=timezone.utc),
        open=Decimal("161.00"),
        high=Decimal("161.20"),
        low=Decimal("160.90"),
        close=Decimal("161.10"),
        volume=100,
        interval_minutes=1,
        source="ANGEL_WS",
    )

  with runner.SessionLocal() as db:
    assert persist_completed_ws_bar(runner, _bar_at(9, 59), db=db) is True   # 15:29 IST -> persisted
    assert persist_completed_ws_bar(runner, _bar_at(10, 0), db=db) is False  # 15:30 IST -> suppressed
    assert persist_completed_ws_bar(runner, _bar_at(10, 5), db=db) is False  # 15:35 IST -> suppressed
    count = len(db.query(MarketCandleRecord).filter(MarketCandleRecord.symbol == "TATASTEEL").all())
    assert count == 1


def test_ws_bars_not_dropped_by_rest_validator_and_warmup_skips_rest(tmp_path, caplog):
  db_url = f"sqlite:///{tmp_path / 'ws_rest_race.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)
  runner.options_engine = MagicMock(orb_formed=True)
  runner.streaming_handler = StreamingFeedHandler()
  runner.streaming_handler.register_instrument("TATASTEEL", "3499")
  runner.streaming_handler.ws_connected = True

  # 1. Simulate REST validator already seeing 09:20 IST (03:50 UTC) bar
  rest_bar = CandleBar(
      symbol="TATASTEEL",
      timestamp_utc=datetime(2026, 12, 22, 3, 50, 0, tzinfo=timezone.utc),
      open=Decimal("160.00"),
      high=Decimal("161.00"),
      low=Decimal("159.50"),
      close=Decimal("160.50"),
      volume=500,
      interval_minutes=1,
      source="BROKER_API",
  )
  assert runner.validator.validate_bar(rest_bar)[0] is True

  # Earlier/same-minute ANGEL_WS bar (03:49 UTC = 09:19 IST) MUST still persist
  ws_bar = CandleBar(
      symbol="TATASTEEL",
      timestamp_utc=datetime(2026, 12, 22, 3, 49, 0, tzinfo=timezone.utc),
      open=Decimal("160.00"),
      high=Decimal("160.80"),
      low=Decimal("159.80"),
      close=Decimal("160.40"),
      volume=300,
      interval_minutes=1,
      source="ANGEL_WS",
  )
  with runner.SessionLocal() as db:
    assert persist_completed_ws_bar(runner, ws_bar, db=db) is True

  # 2. Invalid ANGEL_WS bar MUST log a WARNING with the exact DataQualityEvent type
  bad_ws_bar = CandleBar(
      symbol="TATASTEEL",
      timestamp_utc=datetime(2026, 12, 22, 3, 48, 0, tzinfo=timezone.utc),
      open=Decimal("160.00"),
      high=Decimal("160.50"),
      low=Decimal("159.50"),
      close=Decimal("160.10"),
      volume=100,
      interval_minutes=1,
      source="ANGEL_WS",
  )
  with caplog.at_level("WARNING", logger="app.services.runner_equity"):
    with runner.SessionLocal() as db:
      assert persist_completed_ws_bar(runner, bad_ws_bar, db=db) is False
  assert any("OUT_OF_ORDER_CANDLE" in rec.message for rec in caplog.records)

  # 3. Initial warmup (cached_last_ts is None for BEL) with fresh WS tick skips REST getCandleData
  mock_provider = MagicMock()
  mock_provider.provider_name = "ANGEL_SMARTAPI"
  mock_provider.fetch_1m_candles.return_value = []
  runner.provider = mock_provider
  ts_now = datetime(2026, 12, 22, 3, 46, 0, tzinfo=timezone.utc)
  runner.streaming_handler.last_tick_by_symbol["BEL"] = ts_now - timedelta(seconds=5)
  with runner.SessionLocal() as db:
    prefetch_incremental_bars(runner, db, ["BEL"], ts_now, ts_now)
  assert mock_provider.fetch_1m_candles.call_count == 0


def test_prefetch_nifty_does_not_discard_equity_ws_bars(tmp_path):
  from app.services.runner_options import prefetch_nifty_candles

  db_url = f"sqlite:///{tmp_path / 'ws_nifty_equity.db'}"
  cfg = load_app_config(execution_mode="PAPER", risk_profile_name="NANO_5K", database_url=db_url)
  runner = ScheduledDailyRunner(config=cfg, database_url=db_url, enable_intraday_poll=False)
  runner.options_engine = MagicMock(orb_formed=True)
  runner.streaming_handler = StreamingFeedHandler()
  runner.streaming_handler.register_instrument("NIFTY", "99926000")
  runner.streaming_handler.register_instrument("TATASTEEL", "3499")
  runner.streaming_handler.register_instrument("BEL", "383")
  runner.streaming_handler.ws_connected = True

  t_bar = datetime(2026, 12, 22, 4, 5, 20, tzinfo=timezone.utc)
  runner.streaming_handler.bar_aggregator.process_tick("NIFTY", _make_tick("99926000", t_bar, "25450.00", ltq=0, vol_today=0, seq=1))
  runner.streaming_handler.bar_aggregator.process_tick("TATASTEEL", _make_tick("3499", t_bar, "161.20", ltq=10, vol_today=1000, seq=2))
  runner.streaming_handler.bar_aggregator.process_tick("BEL", _make_tick("383", t_bar, "423.50", ltq=5, vol_today=500, seq=3))

  ts_rollover = datetime(2026, 12, 22, 4, 6, 0, tzinfo=timezone.utc)
  # Running prefetch_nifty_candles first MUST NOT discard TATASTEEL / BEL buckets
  prefetch_nifty_candles(runner, ts_rollover)
  with runner.SessionLocal() as db:
    prefetch_incremental_bars(runner, db, ["TATASTEEL", "BEL"], ts_rollover, ts_rollover)
    nifty_cnt = len(db.query(MarketCandleRecord).filter(MarketCandleRecord.symbol == "NIFTY", MarketCandleRecord.source == "ANGEL_WS").all())
    tata_cnt = len(db.query(MarketCandleRecord).filter(MarketCandleRecord.symbol == "TATASTEEL", MarketCandleRecord.source == "ANGEL_WS").all())
    bel_cnt = len(db.query(MarketCandleRecord).filter(MarketCandleRecord.symbol == "BEL", MarketCandleRecord.source == "ANGEL_WS").all())
  assert nifty_cnt == 1
  assert tata_cnt == 1
  assert bel_cnt == 1
