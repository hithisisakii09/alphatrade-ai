"""Watchdog Daemon & Dead-Man's Switch for AlphaTrade AI v2.0.

Monitors real-time feed freshness during active NSE trading windows (09:15 - 15:30 IST).
Trips the dead-man's switch if market ticks stall for longer than staleness_threshold_seconds (default 180s).
"""

from datetime import datetime, time, timezone
import logging
import threading
from typing import Any, Callable

from app.core.clock import NSECalendar, to_ist
from app.services.notifications import WebhookNotificationService

logger = logging.getLogger("WatchdogService")


class FeedWatchdog:
  """Monitors tick arrival timestamps and raises alerts / trips kill-switch on feed stalls."""

  def __init__(
      self,
      staleness_threshold_seconds: int = 180,
      notification_service: WebhookNotificationService | None = None,
      on_stall_callback: Callable[[str], None] | None = None,
      on_recovery_callback: Callable[[], None] | None = None,
      calendar: NSECalendar | None = None,
  ):
    self.staleness_threshold_seconds = staleness_threshold_seconds
    self.notification_service = notification_service
    self.on_stall_callback = on_stall_callback
    self.on_recovery_callback = on_recovery_callback
    self.calendar = calendar or NSECalendar()
    self.last_tick_time_utc: datetime | None = datetime.now(timezone.utc)
    self.started_at_utc: datetime = datetime.now(timezone.utc)
    self.is_stalled: bool = False
    self.stall_event_count: int = 0
    self.last_alert_time_utc: datetime | None = None
    self.active_symbols: list[str] = []
    self.symbol_last_bar_utc: dict[str, datetime] = {}
    self.symbol_lag_threshold_seconds: int = 300
    self._lock = threading.Lock()

  def record_tick(self, tick_time_utc: datetime | None = None) -> None:
    """Invoked by the runner or data feeder whenever a valid market tick is processed."""
    ts = tick_time_utc or datetime.now(timezone.utc)
    should_notify_recovery = False
    with self._lock:
      self.last_tick_time_utc = ts
      if self.is_stalled:
        logger.info("Watchdog: Feed recovered from stalled state at %s", ts.isoformat())
        self.is_stalled = False
        should_notify_recovery = True
    if should_notify_recovery and self.on_recovery_callback:
      try:
        self.on_recovery_callback()
      except Exception as e:
        logger.warning("Error executing watchdog on_recovery_callback: %s", e)

  def is_in_active_window(self, now_utc: datetime | None = None) -> bool:
    """Checks if current time is within active NSE trading window (09:15 - 15:30 IST on a trading day)."""
    ts = now_utc or datetime.now(timezone.utc)
    if not self.calendar.is_trading_day(ts):
      return False
    dt_ist = to_ist(ts)
    t = dt_ist.time()
    return time(9, 15) <= t < time(15, 30)

  def register_active_symbols(self, symbols: list[str]) -> None:
    """Registers active universe symbols so missing bars after grace period flag stale."""
    with self._lock:
      self.active_symbols = [str(s).upper() for s in symbols if s]

  def record_symbol_bar(self, symbol: str, bar_ts_utc: datetime) -> None:
    """Tracks the latest ingested bar timestamp per active symbol."""
    with self._lock:
      prev = self.symbol_last_bar_utc.get(symbol)
      if prev is None or bar_ts_utc > prev:
        self.symbol_last_bar_utc[symbol] = bar_ts_utc

  def _get_stale_symbols(self, ts: datetime) -> list[dict[str, Any]]:
    """Returns active symbols with >5 min lag (or never ingested after grace period) during 09:15-15:25 IST."""
    dt_ist = to_ist(ts)
    t = dt_ist.time()
    if not (time(9, 15) <= t < time(15, 25)):
      return []
    stale: list[dict[str, Any]] = []
    with self._lock:
      bar_map = dict(self.symbol_last_bar_utc)
      symbols = list(dict.fromkeys([*self.active_symbols, *bar_map.keys()]))
      uptime = max(0.0, (ts - self.started_at_utc).total_seconds())
    for sym in symbols:
      last_bar = bar_map.get(sym)
      if last_bar is None:
        if uptime > self.staleness_threshold_seconds:
          stale.append({"symbol": sym, "lag_seconds": None, "last_bar_utc": None})
        continue
      lag = max(0.0, (ts - last_bar).total_seconds())
      if lag > self.symbol_lag_threshold_seconds:
        stale.append({"symbol": sym, "lag_seconds": round(lag, 1), "last_bar_utc": last_bar.isoformat()})
    return stale

  def _compute_elapsed_seconds(self, ts: datetime, last_tick: datetime | None) -> float:
    if last_tick is None:
      return float("inf")
    dt_ist = to_ist(ts)
    session_open_utc = dt_ist.replace(hour=9, minute=15, second=0, microsecond=0).astimezone(timezone.utc)
    anchor = max(last_tick, session_open_utc)
    return max(0.0, (ts - anchor).total_seconds())

  def get_health_snapshot(self, now_utc: datetime | None = None) -> dict[str, Any]:
    """Read-only feed health snapshot without mutating stall state or firing callbacks."""
    ts = now_utc or datetime.now(timezone.utc)
    active = self.is_in_active_window(ts)
    with self._lock:
      last_tick = self.last_tick_time_utc
      stalled = self.is_stalled
    if not active:
      return {
          "status": "IDLE_OFF_HOURS",
          "is_healthy": True,
          "active_window": False,
          "seconds_since_last_tick": (
              (ts - last_tick).total_seconds() if last_tick else None
          ),
          "staleness_threshold_seconds": self.staleness_threshold_seconds,
          "last_tick_time": last_tick.isoformat() if last_tick else None,
      }
    elapsed = self._compute_elapsed_seconds(ts, last_tick)
    stale_symbols = self._get_stale_symbols(ts)
    is_stalled_now = stalled or elapsed > self.staleness_threshold_seconds
    status_str = "FEED_STALLED" if is_stalled_now else ("STALE_SYMBOLS" if stale_symbols else "HEALTHY")
    return {
        "status": status_str,
        "is_healthy": not is_stalled_now and not stale_symbols,
        "active_window": True,
        "seconds_since_last_tick": (
            round(elapsed, 2) if elapsed != float("inf") else 999999.0
        ),
        "staleness_threshold_seconds": self.staleness_threshold_seconds,
        "last_tick_time": last_tick.isoformat() if last_tick else None,
        "stale_symbols": stale_symbols,
    }

  def check_health(self, now_utc: datetime | None = None) -> dict[str, Any]:
    """Evaluates feed health against staleness threshold and triggers fail-closed actions if stalled."""
    ts = now_utc or datetime.now(timezone.utc)
    active = self.is_in_active_window(ts)

    if not active:
      with self._lock:
        last_tick = self.last_tick_time_utc
      return {
          "status": "IDLE_OFF_HOURS",
          "is_healthy": True,
          "active_window": False,
          "seconds_since_last_tick": (
              (ts - last_tick).total_seconds() if last_tick else None
          ),
          "staleness_threshold_seconds": self.staleness_threshold_seconds,
          "last_tick_time": last_tick.isoformat() if last_tick else None,
      }

    # Within active trading window
    should_trip = False
    reason = ""
    with self._lock:
      last_tick = self.last_tick_time_utc
      elapsed = self._compute_elapsed_seconds(ts, last_tick)
      if elapsed > self.staleness_threshold_seconds:
        if not self.is_stalled:
          self.is_stalled = True
          self.stall_event_count += 1
          should_trip = True
          reason = (
              f"DEAD_MAN_SWITCH: Feed stalled! No market ticks received for {elapsed:.1f}s "
              f"(threshold: {self.staleness_threshold_seconds}s) during active trading hours."
          )

    if elapsed > self.staleness_threshold_seconds:
      if should_trip:
        logger.error(reason)

        # Dispatch notification
        if self.notification_service:
          alert_msg = f"🚨 **DEAD-MAN SWITCH TRIPPED**\nMarket tick feed stalled for {elapsed:.1f}s. Halting order entry."
          try:
            if hasattr(self.notification_service, "send_alert"):
              self.notification_service.send_alert(
                  title="Watchdog Feed Stalled",
                  message=f"Market tick feed stalled for {elapsed:.1f}s during active NSE hours (09:15-15:30 IST).",
                  severity="CRITICAL",
                  details={"elapsed_seconds": round(elapsed, 1), "threshold_seconds": self.staleness_threshold_seconds},
                  background=True,
              )
            elif hasattr(self.notification_service, "send_message_background"):
              self.notification_service.send_message_background(alert_msg)
            else:
              self.notification_service.send_message_sync(alert_msg)
          except Exception as ne:
            logger.warning("Failed to dispatch watchdog alert: %s", ne)

        # Fire callback (e.g. trigger risk engine kill switch)
        if self.on_stall_callback:
          try:
            self.on_stall_callback(reason)
          except Exception as ce:
            logger.error("Watchdog callback error: %s", ce)

      return {
          "status": "FEED_STALLED",
          "is_healthy": False,
          "active_window": True,
          "seconds_since_last_tick": elapsed if elapsed != float("inf") else 999999.0,
          "staleness_threshold_seconds": self.staleness_threshold_seconds,
          "last_tick_time": last_tick.isoformat() if last_tick else None,
      }

    stale_symbols = self._get_stale_symbols(ts)
    status_str = "STALE_SYMBOLS" if stale_symbols else "HEALTHY"
    return {
        "status": status_str,
        "is_healthy": not stale_symbols,
        "active_window": True,
        "seconds_since_last_tick": round(elapsed, 2),
        "staleness_threshold_seconds": self.staleness_threshold_seconds,
        "last_tick_time": last_tick.isoformat() if last_tick else None,
        "stale_symbols": stale_symbols,
    }
