"""Static, allowlisted operational-table maintenance for explicit PAPER scripts."""
from app.core.execution_guard import assert_paper_mode

DELETE_SQL = {
    "trade_signals": "DELETE FROM [trade_signals]",
    "risk_decisions": "DELETE FROM [risk_decisions]",
    "orders": "DELETE FROM [orders]",
    "fills": "DELETE FROM [fills]",
    "positions": "DELETE FROM [positions]",
    "portfolio_snapshots": "DELETE FROM [portfolio_snapshots]",
    "ledger_entries": "DELETE FROM [ledger_entries]",
    "daily_metrics": "DELETE FROM [daily_metrics]",
    "backtest_runs": "DELETE FROM [backtest_runs]",
    "backtest_trades": "DELETE FROM [backtest_trades]",
    "audit_events": "DELETE FROM [audit_events]",
    "data_quality_events": "DELETE FROM [data_quality_events]",
    "indicator_snapshots": "DELETE FROM [indicator_snapshots]",
}

COUNT_SQL = {
    "trade_signals": "SELECT COUNT(*) FROM [trade_signals]",
    "risk_decisions": "SELECT COUNT(*) FROM [risk_decisions]",
    "orders": "SELECT COUNT(*) FROM [orders]",
    "fills": "SELECT COUNT(*) FROM [fills]",
    "positions": "SELECT COUNT(*) FROM [positions]",
    "portfolio_snapshots": "SELECT COUNT(*) FROM [portfolio_snapshots]",
    "ledger_entries": "SELECT COUNT(*) FROM [ledger_entries]",
    "daily_metrics": "SELECT COUNT(*) FROM [daily_metrics]",
    "backtest_runs": "SELECT COUNT(*) FROM [backtest_runs]",
    "backtest_trades": "SELECT COUNT(*) FROM [backtest_trades]",
    "audit_events": "SELECT COUNT(*) FROM [audit_events]",
    "data_quality_events": "SELECT COUNT(*) FROM [data_quality_events]",
    "indicator_snapshots": "SELECT COUNT(*) FROM [indicator_snapshots]",
}


def delete_operational_table(cursor, table):
    assert_paper_mode()
    return cursor.execute(DELETE_SQL[table])


def count_operational_rows(cursor, table):
    return cursor.execute(COUNT_SQL[table]).fetchone()[0]
