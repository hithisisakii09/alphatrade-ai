"""Quick live status snapshot for AlphaTrade AI."""
import os
import httpx
from datetime import datetime

PORT = os.environ.get("PORT", "8080")
BASE = f"http://127.0.0.1:{PORT}"
API_KEY = os.environ.get("ALPHATRADE_API_KEY", "3a4f7a10793a8731f49d9b84c5eba019b7a6226bc9b9df2a86b6804bd6d78833")
HEADERS = {"X-API-Key": API_KEY} if API_KEY else {}

def main():
    now = datetime.now().strftime("%H:%M:%S IST")
    print(f"\n{'='*65}")
    print(f"  ALPHATRADE AI — LIVE TRADING SYSTEM STATUS @ {now}")
    print(f"{'='*65}")

    # 1. Health & Execution Mode
    h = httpx.get(f"{BASE}/health", headers=HEADERS, timeout=10).json()
    wd = h.get("watchdog", {})
    last_tick_s = wd.get("seconds_since_last_tick")
    tick_str = f"{last_tick_s:.1f}s ago" if last_tick_s is not None else "N/A"
    print(f"\n[1] EXECUTION MODE & HEALTH")
    print(f"  Mode           : {h.get('execution_mode')}")
    print(f"  Risk Profile   : {h.get('active_risk_profile')}")
    print(f"  Watchdog       : {wd.get('status')} (Last tick: {tick_str})")
    print(f"  Market Window  : {'OPEN (Active Trading Hours)' if wd.get('active_window') else 'CLOSED'}")

    # 2. Gateways
    gw = httpx.get(f"{BASE}/execution/gateway/status", headers=HEADERS, timeout=10).json()
    print(f"\n[2] GATEWAY CONNECTIVITY")
    print(f"  Default Gateway: {gw.get('default_gateway')}")
    for g in gw.get("gateways", []):
        print(f"  • {g.get('name')} ({g.get('protocol')}): connected={g.get('connected')}")

    # 3. Portfolio & Live Margin
    try:
        pf = httpx.get(f"{BASE}/portfolio", headers=HEADERS, timeout=25).json()
        print(f"\n[3] PORTFOLIO & ANGEL ONE RMS FUNDS")
        cash = pf.get("cash_balance_inr", pf.get("cash_balance", "0.00"))
        deployed = pf.get("deployed_exposure_inr", pf.get("deployed_capital", "0.00"))
        net_eq = pf.get("net_equity_inr", pf.get("net_equity", cash))
        print(f"  Available Cash : Rs. {float(cash):,.2f}")
        print(f"  Deployed Margin: Rs. {float(deployed):,.2f}")
        print(f"  Net Equity     : Rs. {float(net_eq):,.2f}")
    except Exception as e:
        print(f"\n[3] PORTFOLIO: {e}")

    # 4. Positions
    pos_resp = httpx.get(f"{BASE}/positions", headers=HEADERS, timeout=10).json()
    pos = pos_resp if isinstance(pos_resp, list) else pos_resp.get("positions", [])
    open_pos = [p for p in pos if p.get("status") == "OPEN"]
    print(f"\n[4] OPEN POSITIONS (Live Angel One)")
    print(f"  Open Count     : {len(open_pos)}")
    for p in open_pos:
        print(f"  • {p.get('symbol')} | Qty: {p.get('quantity')} | Entry: Rs. {p.get('entry_price')} | Unrealized PnL: Rs. {p.get('unrealized_pnl', '0.00')}")
    if not open_pos:
        print("  • No active open positions (Capital 100% protected in cash)")

    # 5. Orders
    orders_resp = httpx.get(f"{BASE}/orders", headers=HEADERS, timeout=10).json()
    orders = orders_resp if isinstance(orders_resp, list) else orders_resp.get("orders", [])
    print(f"\n[5] ORDERS (Today's Session)")
    print(f"  Total Logged   : {len(orders)}")
    for o in orders[:8]:
        sym = o.get("symbol")
        side = o.get("side", o.get("transaction_type", "BUY"))
        qty = o.get("requested_qty", o.get("quantity"))
        px = o.get("reference_price", o.get("price"))
        st = o.get("status")
        print(f"  • {sym} | {side} | qty={qty} | ref_price={px} | status={st}")

    # 6. Breakout Signals
    try:
        sigs_resp = httpx.get(f"{BASE}/signals", headers=HEADERS, timeout=10).json()
        sigs = sigs_resp if isinstance(sigs_resp, list) else sigs_resp.get("signals", [])
        today_sigs = [s for s in sigs if s.get("session_date") == datetime.now().strftime("%Y-%m-%d")]
        print(f"\n[6] BREAKOUT SIGNALS SCANNED TODAY")
        print(f"  Today's Count  : {len(today_sigs)}")
        for s in today_sigs[:6]:
            print(f"  • {s.get('symbol')} | Status: {s.get('status')} | Price: Rs.{s.get('signal_price')} | ORB High: Rs.{s.get('orb_high')}")
    except Exception as e:
        print(f"\n[6] SIGNALS: {e}")

    # 7. Scheduler Lifecycle
    try:
        runner = httpx.get(f"{BASE}/runner/status", headers=HEADERS, timeout=10).json()
        jobs = runner.get("jobs", [])
        print(f"\n[7] INTRADAY SCHEDULER")
        print(f"  Scheduler Active: {runner.get('is_running')} ({len(jobs)} jobs scheduled)")
        for j in jobs:
            print(f"  • {j.get('id'):26s} | {j.get('name')}")
    except Exception as e:
        print(f"\n[7] SCHEDULER: {e}")

    print(f"\n{'='*65}")
    print(f"  Execution Window : 09:15 - 14:30 IST")
    print(f"  EOD Liquidation  : 15:00 IST")
    print(f"{'='*65}\n")

if __name__ == "__main__":
    main()
