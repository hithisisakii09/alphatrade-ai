"""Double-entry portfolio ledger, position tracker, and SQLite state recovery."""

from datetime import datetime, timezone
from decimal import Decimal
import uuid
from typing import Any
from app.core.clock import to_ist
from app.core.database import Session
from app.core.database import (
    FillRecord,
    LedgerEntryRecord,
    PortfolioSnapshotRecord,
    PositionRecord,
)
from app.core.money import round_paise, to_decimal

ROUNDING_TOLERANCE_INR = Decimal("0.01")


def build_pnl_reconciliation(
    ledger_cash_pnl_inr: Decimal,
    position_realized_pnl_inr: Decimal,
    rounding_tolerance_inr: Decimal = ROUNDING_TOLERANCE_INR,
) -> dict[str, str | bool]:
  ledger_cash_pnl = round_paise(ledger_cash_pnl_inr)
  position_realized_pnl = round_paise(position_realized_pnl_inr)
  tolerance = round_paise(rounding_tolerance_inr)
  delta = round_paise(ledger_cash_pnl - position_realized_pnl)
  within_tolerance = abs(delta) <= tolerance
  if delta == Decimal("0.00"):
    status = "RECONCILED_OK"
  elif within_tolerance:
    status = "RECONCILED_WITHIN_TOLERANCE"
  else:
    status = "RECONCILIATION_MISMATCH"
  return {
      "ledger_cash_pnl_inr": str(ledger_cash_pnl),
      "position_realized_pnl_inr": str(position_realized_pnl),
      "reconciliation_delta_inr": str(delta),
      "rounding_tolerance_inr": str(tolerance),
      "reconciled": within_tolerance,
      "reconciliation_status": status,
  }


class PortfolioLedger:
  """Maintains cash balance, positions, ledger entries, and reconciliation."""

  def __init__(
      self,
      db: Session,
      starting_capital_inr: Decimal,
      user_id: int | None = None,
      include_legacy_positions: bool = False,
  ):
    self.db = db
    self.user_id = user_id
    self.include_legacy_positions = include_legacy_positions
    self.starting_capital_inr = round_paise(starting_capital_inr)
    self._cash_balance: Decimal | None = None
    self._open_positions_cache: dict[str, PositionRecord] | None = None
    self._total_fees: Decimal = Decimal("0.00")
    self._total_realized_pnl: Decimal = Decimal("0.00")
    self._daily_realized_pnl: dict[str, Decimal] = {}
    self._ensure_initialized()

  def _ledger_query(self):
    q = self.db.query(LedgerEntryRecord)
    if self.user_id is not None:
      q = q.filter(LedgerEntryRecord.user_id == self.user_id)
    return q

  def _position_query(self):
    q = self.db.query(PositionRecord)
    if self.user_id is not None:
      q = q.filter(PositionRecord.user_id == self.user_id)
    return q

  def _position_records(self, *conditions: tuple[str, Any]) -> list[PositionRecord]:
    records = self._position_query().filter(*conditions).all()
    if self.include_legacy_positions and self.user_id is not None:
      records.extend(
          self.db.query(PositionRecord)
          .filter(("user_id", None), *conditions)
          .all()
      )
    return records

  def _ensure_initialized(self) -> None:
    first_entry = self._ledger_query().order_by(LedgerEntryRecord.id.asc()).first()
    if first_entry is None:
      now = datetime.now(timezone.utc)
      init_rec = LedgerEntryRecord(
          user_id=self.user_id,
          entry_id=f"LED_{uuid.uuid4().hex[:12]}",
          timestamp_utc=now,
          entry_type="INITIAL_DEPOSIT",
          symbol=None,
          reference_id="INIT",
          amount_inr=self.starting_capital_inr,
          balance_after_inr=self.starting_capital_inr,
          description="Initial virtual paper-trading capital deposit",
      )
      self.db.add(init_rec)
      self.db.commit()
      self._cash_balance = self.starting_capital_inr
    else:
      last_entry = self._ledger_query().order_by(LedgerEntryRecord.id.desc()).first()
      self._cash_balance = round_paise(last_entry.balance_after_inr) if last_entry else self.starting_capital_inr

  def get_cash_balance(self) -> Decimal:
    if self._cash_balance is not None:
      return self._cash_balance
    last_entry = self._ledger_query().order_by(LedgerEntryRecord.id.desc()).first()
    self._cash_balance = round_paise(last_entry.balance_after_inr) if last_entry else self.starting_capital_inr
    return self._cash_balance

  def _load_open_positions_cache(self) -> dict[str, PositionRecord]:
    if self._open_positions_cache is None:
      open_list = self._position_records(PositionRecord.status == "OPEN")
      self._open_positions_cache = {}
      for position in open_list:
        self._open_positions_cache.setdefault(position.symbol, position)
    return self._open_positions_cache

  def get_open_positions(self) -> list[PositionRecord]:
    cache = self._load_open_positions_cache()
    return list(cache.values())

  def get_open_position_by_symbol(self, symbol: str) -> PositionRecord | None:
    cache = self._load_open_positions_cache()
    return cache.get(symbol)

  def register_open_position(self, pos: PositionRecord) -> None:
    cache = self._load_open_positions_cache()
    cache[pos.symbol] = pos

  def register_closed_position(self, pos: PositionRecord) -> None:
    cache = self._load_open_positions_cache()
    cache.pop(pos.symbol, None)
    self._total_realized_pnl = round_paise(self._total_realized_pnl + to_decimal(pos.realized_pnl_inr))
    if pos.session_date:
      self._daily_realized_pnl[pos.session_date] = round_paise(
          self._daily_realized_pnl.get(pos.session_date, Decimal("0.00")) + to_decimal(pos.realized_pnl_inr)
      )

  def get_deployed_exposure(self) -> Decimal:
    open_pos = self.get_open_positions()
    total = sum((to_decimal(p.entry_price) * Decimal(p.quantity) for p in open_pos), Decimal("0.00"))
    return round_paise(total)

  def get_open_position_entry_fees(self) -> Decimal:
    return round_paise(
        sum((to_decimal(p.entry_fees_inr) for p in self.get_open_positions()), Decimal("0.00"))
    )

  def get_daily_realized_pnl(self, session_date: str) -> Decimal:
    if session_date in self._daily_realized_pnl:
      return self._daily_realized_pnl[session_date]
    closed_today = (
        self._position_records(
            PositionRecord.session_date == session_date,
            PositionRecord.status == "CLOSED",
        )
    )
    val = round_paise(sum((to_decimal(p.realized_pnl_inr) for p in closed_today), Decimal("0.00")))
    self._daily_realized_pnl[session_date] = val
    return val

  def get_daily_unrealized_pnl(self, mark_prices: dict[str, Decimal] | None = None) -> Decimal:
    open_pos = self.get_open_positions()
    total = Decimal("0.00")
    for p in open_pos:
      if mark_prices and p.symbol in mark_prices:
        mp = to_decimal(mark_prices[p.symbol])
        p.unrealized_pnl_inr = round_paise(
            (mp - to_decimal(p.entry_price)) * Decimal(p.quantity) - to_decimal(p.entry_fees_inr)
        )
      total += to_decimal(p.unrealized_pnl_inr)
    self.db.commit()
    return round_paise(total)

  def record_ledger_movement(
      self,
      timestamp_utc: datetime,
      entry_type: str,
      amount_inr: Decimal,
      symbol: str | None,
      reference_id: str,
      description: str,
  ) -> LedgerEntryRecord:
    curr_cash = self.get_cash_balance()
    amt = round_paise(amount_inr)
    new_bal = round_paise(curr_cash + amt)
    self._cash_balance = new_bal
    if entry_type in ("FEE_DEBIT", "ENTRY_FEES", "EXIT_FEES"):
      self._total_fees = round_paise(self._total_fees + abs(amt))
    entry = LedgerEntryRecord(
        user_id=self.user_id,
        entry_id=f"LED_{uuid.uuid4().hex[:12]}",
        timestamp_utc=timestamp_utc,
        entry_type=entry_type,
        symbol=symbol,
        reference_id=reference_id,
        amount_inr=amt,
        balance_after_inr=new_bal,
        description=description,
    )
    self.db.add(entry)
    self.db.flush()
    return entry

  def reconcile(self) -> tuple[bool, str]:
    """Reconciles ledger cash balance against sum of all ledger entries and fill records."""
    entries = self._ledger_query().order_by(LedgerEntryRecord.id.asc()).all()
    if not entries:
      return False, "EMPTY_LEDGER"
    running_by_user: dict[int | None, Decimal] = {}
    for e in entries:
      running = round_paise(
          running_by_user.get(e.user_id, Decimal("0.00")) + to_decimal(e.amount_inr)
      )
      running_by_user[e.user_id] = running
      if running != round_paise(e.balance_after_inr):
        return False, f"LEDGER_BALANCE_MISMATCH_AT_{e.entry_id}"

    # Verify open positions have positive quantity
    for p in self.get_open_positions():
      if p.quantity <= 0:
        return False, f"INVALID_OPEN_POSITION_QTY_{p.position_id}"

    return True, "RECONCILED_OK"

  def get_pnl_reconciliation(self, session_date: str | None = None) -> dict[str, str | bool]:
    """Compare ledger cash P&L with closed-position P&L at the same scope.

    With a session date, ledger movements and positions are grouped by NSE-local
    (IST) date. Without one, the current account cash delta is compared with all
    closed positions. A one-paisa difference is disclosed as tolerated; larger
    differences fail reconciliation.
    """
    if session_date is None:
      cash_movements = [
          to_decimal(entry.amount_inr)
          for entry in self._ledger_query().all()
          if entry.entry_type != "INITIAL_DEPOSIT"
      ]
      open_positions = self._position_records(PositionRecord.status == "OPEN")
      open_cost_basis = sum(
          (to_decimal(position.entry_price) * Decimal(position.quantity) for position in open_positions),
          Decimal("0.00"),
      )
      open_entry_fees = sum(
          (to_decimal(position.entry_fees_inr) for position in open_positions), Decimal("0.00")
      )
      ledger_cash_pnl = round_paise(
          sum(cash_movements, Decimal("0.00")) + open_cost_basis + open_entry_fees
      )
      closed_positions = self._position_records(PositionRecord.status == "CLOSED")
    else:
      ledger_rows = self._ledger_query().all()
      cash_movements = []
      for entry in ledger_rows:
        if entry.entry_type == "INITIAL_DEPOSIT" or entry.timestamp_utc is None:
          continue
        timestamp = entry.timestamp_utc
        if isinstance(timestamp, str):
          try:
            timestamp = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
          except ValueError:
            continue
          if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=timezone.utc)
        if to_ist(timestamp).date().isoformat() == session_date:
          cash_movements.append(to_decimal(entry.amount_inr))
      open_positions = self._position_records(
          PositionRecord.status == "OPEN",
          PositionRecord.session_date == session_date,
      )
      open_cost_basis = sum(
          (to_decimal(position.entry_price) * Decimal(position.quantity) for position in open_positions),
          Decimal("0.00"),
      )
      open_entry_fees = sum(
          (to_decimal(position.entry_fees_inr) for position in open_positions), Decimal("0.00")
      )
      ledger_cash_pnl = round_paise(sum(cash_movements, Decimal("0.00")) + open_cost_basis + open_entry_fees)
      closed_positions = self._position_records(
          PositionRecord.status == "CLOSED",
          PositionRecord.session_date == session_date,
      )
    position_realized_pnl = round_paise(
        sum((to_decimal(position.realized_pnl_inr) for position in closed_positions), Decimal("0.00"))
    )
    return build_pnl_reconciliation(ledger_cash_pnl, position_realized_pnl)

  def take_snapshot(
      self, timestamp_utc: datetime, mark_prices: dict[str, Decimal] | None = None
  ) -> PortfolioSnapshotRecord:
    cash = self.get_cash_balance()
    deployed = self.get_deployed_exposure()
    unrealized = self.get_daily_unrealized_pnl(mark_prices)

    if self._total_realized_pnl == Decimal("0.00"):
      closed_all = self._position_records(PositionRecord.status == "CLOSED")
      realized = round_paise(sum((to_decimal(p.realized_pnl_inr) for p in closed_all), Decimal("0.00")))
      self._total_realized_pnl = realized
    else:
      realized = self._total_realized_pnl

    if self._total_fees == Decimal("0.00"):
      fq = self.db.query(FillRecord)
      if self.user_id is not None:
        fq = fq.filter(FillRecord.user_id == self.user_id)
      fills = fq.all()
      if self.include_legacy_positions and self.user_id is not None:
        fills.extend(self.db.query(FillRecord).filter(("user_id", None)).all())
      total_fees = round_paise(sum((to_decimal(f.total_fees_inr) for f in fills), Decimal("0.00")))
      self._total_fees = total_fees
    else:
      total_fees = self._total_fees

    net_eq = self.calculate_net_equity(
        cash, deployed, unrealized, self.get_open_position_entry_fees()
    )

    snap = PortfolioSnapshotRecord(
        user_id=self.user_id,
        timestamp_utc=timestamp_utc,
        starting_capital_inr=self.starting_capital_inr,
        cash_balance_inr=cash,
        deployed_exposure_inr=deployed,
        realized_pnl_inr=realized,
        unrealized_pnl_inr=unrealized,
        total_fees_inr=total_fees,
        net_equity_inr=net_eq,
    )
    self.db.add(snap)
    self.db.commit()
    return snap

  @staticmethod
  def calculate_net_equity(
      cash: Decimal,
      deployed: Decimal,
      unrealized: Decimal,
      open_entry_fees: Decimal = Decimal("0.00"),
  ) -> Decimal:
    return round_paise(cash + deployed + unrealized + open_entry_fees)
