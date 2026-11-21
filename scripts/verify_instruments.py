"""Read-only configured-instrument comparison against an Angel One master snapshot."""
import argparse
import json
from decimal import Decimal
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
MASTER_URL = "https://margincalculator.angelbroking.com/OpenAPI_File/files/OpenAPIScripMaster.json"


def lot(value):
  number = Decimal(str(value))
  if not number.is_finite() or number <= 0 or number != number.to_integral_value():
    raise ValueError("Lot size must be a positive integer")
  return int(number)


def verify(config, master):
  if not isinstance(config, dict) or not config or not isinstance(master, list) or not master:
    raise ValueError("Nonempty instrument mapping and master list are required")
  index = {}
  for row in master:
    key = (str(row.get("exch_seg", "")).upper(), str(row.get("symbol", "")).upper())
    index.setdefault(key, []).append(row)
  differences = []
  seen = set()
  for alias, item in sorted(config.items()):
    exchange = str(item.get("exchange", "")).upper()
    symbol = str(item.get("tradingsymbol", "")).upper()
    token = str(item.get("token", ""))
    def mismatch(field, expected, actual):
      differences.append({"symbol": alias, "field": field, "configured": str(expected), "master": str(actual)})
    if exchange not in ("NSE", "NFO"):
      mismatch("exchange", exchange, "NSE or NFO required")
    if not symbol or not token:
      mismatch("identity", symbol + "/" + token, "nonempty symbol and token required")
    if (exchange, token) in seen:
      mismatch("token", token, "duplicate configured token/exchange")
    seen.add((exchange, token))
    rows = index.get((exchange, symbol), [])
    if len(rows) != 1:
      mismatch("symbol/exchange", f"{symbol}/{exchange}", "missing or ambiguous")
      continue
    row = rows[0]
    if token != str(row.get("token", "")):
      mismatch("token", token, row.get("token"))
    try:
      configured_lot = lot(item.get("lotsize"))
      master_lot = lot(row.get("lotsize"))
      if configured_lot != master_lot:
        mismatch("lotsize", configured_lot, master_lot)
    except (ValueError, ArithmeticError):
      mismatch("lotsize", item.get("lotsize"), row.get("lotsize"))
  return differences


def main(argv=None):
  parser = argparse.ArgumentParser(description=__doc__)
  parser.add_argument("--config", type=Path, default=ROOT / "config/instruments.json")
  source = parser.add_mutually_exclusive_group(required=True)
  source.add_argument("--snapshot", type=Path)
  source.add_argument("--fetch", action="store_true", help="Opt in to one unauthenticated public GET")
  args = parser.parse_args(argv)
  try:
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    if args.fetch:
      import httpx
      response = httpx.get(MASTER_URL, timeout=30, follow_redirects=False)
      response.raise_for_status()
      master = response.json()
    else:
      master = json.loads(args.snapshot.read_text(encoding="utf-8-sig"))
    differences = verify(config, master)
  except (OSError, ValueError, ArithmeticError) as exc:
    print(f"FAIL: {exc}", file=sys.stderr)
    return 2
  except Exception as exc:
    print(f"FAIL: public master unavailable ({type(exc).__name__})", file=sys.stderr)
    return 2
  print("Symbol | Field | Configured | Master")
  for row in differences:
    print(" | ".join(row[key] for key in ("symbol", "field", "configured", "master")))
  print(f"{'FAIL' if differences else 'PASS'}: {len(config)} instruments, {len(differences)} mismatches")
  return 1 if differences else 0


if __name__ == "__main__":
  raise SystemExit(main())
