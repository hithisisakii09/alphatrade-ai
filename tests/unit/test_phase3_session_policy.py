"""Registry coverage and explicit whole-session exclusions without synthetic candles."""
import csv
import json
from datetime import timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from app.core.clock import ist_datetime, to_ist
from app.data.instruments import InstrumentRegistry
from scripts.run_phase3_validation import load_csvs, write_report


@pytest.mark.parametrize("symbol", ["TATASTEEL", "ITC", "WIPRO", "NTPC", "POWERGRID", "RELIANCE", "TCS", "SBIN"])
def test_phase3_symbols_resolve_in_both_registries(symbol):
  registry = InstrumentRegistry()
  broker = json.loads((Path(__file__).resolve().parents[2] / "config/instruments.json").read_text())
  instrument = registry.get(symbol)
  assert instrument is not None
  assert instrument.symbol == symbol
  assert instrument.exchange == broker[symbol]["exchange"] == "NSE"
  assert broker[symbol]["tradingsymbol"] == symbol + "-EQ"
  assert registry.is_eligible(symbol)[0]
  if symbol == "WIPRO":
    assert instrument.isin == "INE075A01022"
    assert instrument.tick_size == Decimal("0.01")


def make_csv(path, corrupt=False):
  with path.open("w", newline="", encoding="utf-8") as stream:
    writer = csv.writer(stream)
    writer.writerow(["symbol", "timestamp_utc", "open", "high", "low", "close", "volume"])
    for day in (10, 11):
      start = ist_datetime(2026, 11, day, 9, 15)
      for minute in range(375):
        if day == 11 and 360 <= minute < 374:
          continue
        writer.writerow(["WIPRO", (start + timedelta(minutes=minute)).isoformat(), "150", "151", "149",
                         "NaN" if corrupt and day == 11 and minute == 0 else "150.12", "100"])


def test_incomplete_session_default_fails_closed(tmp_path):
  path = tmp_path / "WIPRO_1m.csv"
  make_csv(path)
  with pytest.raises(ValueError, match="incomplete regular session"):
    load_csvs([path])


def test_opt_in_skips_whole_session_without_filling_or_changing_bars(tmp_path):
  path = tmp_path / "WIPRO_1m.csv"
  make_csv(path)
  original = path.read_bytes()
  quality = {}
  bars = load_csvs([path], skip_incomplete_sessions=True, data_quality=quality)["WIPRO"]
  assert path.read_bytes() == original
  assert len(bars) == 375
  assert {to_ist(bar.timestamp_utc).date().isoformat() for bar in bars} == {"2026-11-10"}
  assert all(bar.close == Decimal("150.12") and bar.volume == 100 for bar in bars)
  assert quality["WIPRO"]["excluded_dates"] == ["2026-11-11"]
  assert quality["WIPRO"]["missing_minutes_ist"]["2026-11-11"] == [f"15:{minute:02d}" for minute in range(15, 29)]
  report = {"status": "FAIL", "results": [], "session_policy": "SKIP_INCOMPLETE_SESSIONS", "data_quality": quality}
  write_report(report, tmp_path / "reports")
  text = (tmp_path / "reports/phase3_oos_summary.md").read_text()
  assert "2026-11-11" in text and "Excluded sessions" in text
  assert json.loads((tmp_path / "reports/phase3_oos_summary.json").read_text())["data_quality"] == quality


def test_skip_flag_never_ignores_invalid_ohlcv(tmp_path):
  path = tmp_path / "WIPRO_1m.csv"
  make_csv(path, corrupt=True)
  with pytest.raises(ValueError, match="finite and positive"):
    load_csvs([path], skip_incomplete_sessions=True)
