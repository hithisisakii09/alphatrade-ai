"""UTC storage and Asia/Kolkata (IST) boundary clock & NSE trading calendar service."""

from datetime import date, datetime, time, timezone
import json
import os
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
UTC = timezone.utc


def ensure_utc(dt: datetime) -> datetime:
  """Ensures a datetime is timezone-aware and normalized to UTC."""
  if dt.tzinfo is None:
    raise ValueError("Naive datetime is prohibited; provide timezone-aware datetime.")
  return dt.astimezone(UTC)


def to_ist(dt: datetime) -> datetime:
  """Converts a timezone-aware datetime to Asia/Kolkata (IST)."""
  return ensure_utc(dt).astimezone(IST)


def format_utc_timestamp(dt: datetime | None) -> str | None:
  """Formats a timestamp for API output in normalized UTC."""
  return ensure_utc(dt).isoformat() if dt is not None else None


def format_ist_timestamp(dt: datetime | None) -> str | None:
  """Formats a timestamp for API/UI output with an explicit IST suffix."""
  return f"{to_ist(dt).strftime('%Y-%m-%d %H:%M:%S')} IST" if dt is not None else None


def ist_datetime(year: int, month: int, day: int, hour: int, minute: int, second: int = 0) -> datetime:
  """Constructs an IST datetime and returns its UTC representation for storage/comparison."""
  local_dt = datetime(year, month, day, hour, minute, second, tzinfo=IST)
  return local_dt.astimezone(UTC)


class NSECalendar:
  """Versioned NSE trading calendar handling holidays, weekends, and special sessions."""

  def __init__(self, calendar_path: str | None = None):
    self.holidays: set[str] = set()
    self.special_sessions: dict[str, dict] = {}
    if calendar_path is None:
      base = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
      cal_dir = os.path.join(base, "config", "calendar")
      cal_files = sorted(
          os.path.join(cal_dir, f)
          for f in os.listdir(cal_dir)
          if f.startswith("nse_calendar_") and f.endswith(".json")
      )
      if not cal_files:
        cal_files = [os.path.join(cal_dir, "nse_calendar_2026.json")]
    else:
      cal_files = [calendar_path]

    data: dict = {}
    for path in cal_files:
      with open(path, "r") as f:
        year_data = json.load(f)
      data = year_data
      for k, v in year_data.items():
        if k == "holidays" or k.startswith("holidays_"):
          self.holidays.update(v or [])
      for s in year_data.get("special_sessions", []):
        self.special_sessions[s["date"]] = s

    self.version: str = data["version"]
    self.regular_open = time.fromisoformat(data["regular_session"]["open"])
    self.regular_close = time.fromisoformat(data["regular_session"]["close"])
    self.orb_start = time.fromisoformat(data["orb_window"]["start"])
    self.orb_end = time.fromisoformat(data["orb_window"]["end"])
    self.entry_cutoff = time.fromisoformat(data["entry_cutoff"])
    self.liquidation_start = time.fromisoformat(data["liquidation_start"])
    self.liquidation_deadline = time.fromisoformat(data["liquidation_deadline"])

  def is_trading_day(self, d: date | datetime) -> bool:
    if isinstance(d, datetime):
      d = to_ist(d).date()
    d_str = d.isoformat()
    if d_str in self.special_sessions:
      return True
    if d.weekday() >= 5:
      return False
    return d_str not in self.holidays

  def is_orb_eligible_session(self, d: date | datetime) -> bool:
    if isinstance(d, datetime):
      d = to_ist(d).date()
    d_str = d.isoformat()
    if d_str in self.special_sessions:
      return bool(self.special_sessions[d_str].get("allow_intraday_orb", False))
    return self.is_trading_day(d)

  def get_session_state(self, dt_utc: datetime) -> str:
    dt_ist = to_ist(dt_utc)
    d = dt_ist.date()
    t = dt_ist.time()
    if not self.is_trading_day(d):
      return "CLOSED_HOLIDAY_OR_WEEKEND"
    d_str = d.isoformat()
    if d_str in self.special_sessions:
      spec = self.special_sessions[d_str]
      s_open = time.fromisoformat(spec["open"])
      s_close = time.fromisoformat(spec["close"])
      if s_open <= t < s_close:
        return "SPECIAL_SESSION"
      return "CLOSED"
    if t < self.regular_open or t >= self.regular_close:
      return "CLOSED"
    if self.orb_start <= t < self.orb_end:
      return "OPENING_RANGE_FORMATION"
    if self.orb_end <= t < self.entry_cutoff:
      return "ACTIVE_TRADING_WINDOW"
    if self.entry_cutoff <= t < self.liquidation_start:
      return "NO_NEW_ENTRIES_MANAGE_ONLY"
    if self.liquidation_start <= t <= self.liquidation_deadline:
      return "EOD_LIQUIDATION_WINDOW"
    return "CLOSING_AUCTION_WINDOW"
