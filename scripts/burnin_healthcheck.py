"""Authenticated GET-only paper burn-in checks and append-only session telemetry."""
import argparse
from datetime import date, datetime, timedelta, time, timezone
from decimal import Decimal
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import httpx
from app.core.clock import NSECalendar, to_ist
from app.core.config import _load_env_file
from app.core.execution_guard import assert_paper_mode


def count_clean_sessions(rows, now, calendar):
  """Any failed observation dirties a date; missing trading days break the streak."""
  local = to_ist(now)
  day = local.date()
  if local.time() < time(15, 15):
    day -= timedelta(days=1)
  grouped = {}
  for row in rows:
    if row.get("trading_session"):
      grouped.setdefault(row["session_date"], []).append(row)
  count = 0
  for _ in range(366):
    if calendar.is_trading_day(day):
      observations = grouped.get(day.isoformat(), [])
      if not observations or any(row.get("passed") is not True for row in observations):
        break
      if not any(row.get("eod") is True for row in observations) or not any(row.get("market_observed") is True for row in observations):
        break
      count += 1
    day -= timedelta(days=1)
  return count


def collect(client, now, calendar):
  local = to_ist(now)
  trading = calendar.is_trading_day(local.date())
  market = trading and time(9, 15) <= local.time() < time(15, 30)
  eod = trading and local.time() >= time(15, 15)
  payloads = {}
  errors = []
  for name, path in {"health": "/health", "runner": "/runner/status",
                     "state": "/system/burnin/status", "shadow": "/execution/reconciliation/status"}.items():
    try:
      response = client.get(path)
      response.raise_for_status()
      payloads[name] = response.json()
    except (httpx.HTTPError, ValueError) as exc:
      errors.append(f"{name}: {type(exc).__name__}")
      payloads[name] = {}
  health, runner, state, shadow = (payloads[name] for name in ("health", "runner", "state", "shadow"))
  checks = {"api_responses": not errors,
            "paper_mode": health.get("execution_mode") == state.get("execution_mode") == "PAPER",
            "health": health.get("status") == "OK",
            "scheduler": runner.get("is_running") is True and runner.get("poller_enabled") is True and runner.get("jobs_count", 0) >= 8,
            "ledger": state.get("ledger_reconciled") is True,
            "kill_switch_clear": state.get("kill_switch_active") is False,
            "journal": state.get("journal", {}).get("unknown") == 0 and state.get("journal", {}).get("stuck") == 0,
            "shadow": shadow.get("status") == "HEALTHY" and shadow.get("discrepancies_count") == 0 and Decimal(str(shadow.get("margin_discrepancy_inr", "NaN"))).is_zero(),
            "eod_flat": not eod or state.get("open_positions_count") == 0}
  checks["watchdog"] = True
  for watchdog in (health.get("watchdog", {}), runner.get("watchdog", {})):
    checks["watchdog"] &= watchdog.get("is_healthy") is True
    if market:
      try:
        age = Decimal(str(watchdog.get("seconds_since_last_tick")))
        checks["watchdog"] &= watchdog.get("active_window") is True and age.is_finite() and Decimal("0") <= age <= Decimal("180")
      except ArithmeticError:
        checks["watchdog"] = False
  return {"timestamp_utc": now.isoformat(), "session_date": local.date().isoformat(),
          "trading_session": trading, "market_observed": market, "eod": eod,
          "passed": all(checks.values()), "checks": checks, "errors": errors,
          "journal": state.get("journal", {}), "open_positions_count": state.get("open_positions_count")}


def append_observation(path, row, now, calendar):
  path.parent.mkdir(parents=True, exist_ok=True)
  # Fail closed if earlier history is corrupt; never discard failed sessions.
  rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()] if path.exists() else []
  rows.append(row)
  row["consecutive_clean_sessions"] = count_clean_sessions(rows, now, calendar)
  row["fourteen_session_gate"] = row["consecutive_clean_sessions"] >= 14
  with path.open("a", encoding="utf-8") as stream:
    stream.write(json.dumps(row, sort_keys=True, allow_nan=False) + "\n")
    stream.flush()
    os.fsync(stream.fileno())
  return row


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--base-url", default="http://localhost:8000")
  parser.add_argument("--log", type=Path, default=ROOT / "data/burnin_log.jsonl")
  args = parser.parse_args(argv)
  now = datetime.now(timezone.utc)
  calendar = NSECalendar()
  try:
    _load_env_file()
    assert_paper_mode()
    url = urlsplit(args.base_url)
    if url.username or url.password or url.query or url.fragment or url.path not in ("", "/"):
      raise ValueError("Base URL must contain only the API origin")
    if url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("localhost", "127.0.0.1", "::1")):
      raise ValueError("Non-local APIs require HTTPS")
    key = os.environ.get("ALPHATRADE_API_KEY", "").strip()
    if not key:
      raise ValueError("ALPHATRADE_API_KEY is required")
    with httpx.Client(base_url=args.base_url.rstrip("/"), headers={"X-API-Key": key}, timeout=8, follow_redirects=False) as client:
      row = collect(client, now, calendar)
  except (ValueError, ArithmeticError, RuntimeError, TypeError) as exc:
    local = to_ist(now)
    row = {"timestamp_utc": now.isoformat(), "session_date": local.date().isoformat(),
           "trading_session": calendar.is_trading_day(local.date()), "market_observed": False,
           "eod": local.time() >= time(15, 15), "passed": False,
           "checks": {"configuration_or_telemetry": False}, "errors": [type(exc).__name__]}
  try:
    result = append_observation(args.log, row, now, calendar)
  except (OSError, ValueError, KeyError, TypeError):
    print("FAIL: burn-in history could not be read or appended", file=sys.stderr)
    return 2
  print(json.dumps(result, sort_keys=True))
  return 0 if result["passed"] else 1


if __name__ == "__main__":
  raise SystemExit(main())
