"""Durable, atomic reservation of broker order dispatches before network I/O."""
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
import threading


class OrderDispatchJournal:
  def __init__(self, path: str):
    if path != ":memory:":
      Path(path).parent.mkdir(parents=True, exist_ok=True)
    self.conn = sqlite3.connect(path, timeout=10, check_same_thread=False)
    self.conn.execute("PRAGMA busy_timeout=10000")
    self.conn.execute("PRAGMA journal_mode=WAL")
    self.conn.execute("BEGIN IMMEDIATE")
    self.conn.execute("CREATE TABLE IF NOT EXISTS dispatches (account TEXT, key TEXT, fingerprint TEXT NOT NULL, tag TEXT NOT NULL, response TEXT, PRIMARY KEY(account, key))")
    columns = {row[1] for row in self.conn.execute("PRAGMA table_info(dispatches)")}
    if "created_at_utc" not in columns:
      self.conn.execute("ALTER TABLE dispatches ADD COLUMN created_at_utc TEXT")
    self.conn.commit()
    self.lock = threading.RLock()

  def reserve(self, account, key, fingerprint, tag):
    with self.lock:
      try:
        self.conn.execute("BEGIN IMMEDIATE")
        row = self.conn.execute("SELECT fingerprint, response FROM dispatches WHERE account=? AND key=?", (account, key)).fetchone()
        if row:
          if row[0] != fingerprint:
            raise ValueError("Idempotency key already belongs to a different order")
          return False, json.loads(row[1]) if row[1] else None
        self.conn.execute("INSERT INTO dispatches(account,key,fingerprint,tag,created_at_utc) VALUES(?,?,?,?,?)", (account,key,fingerprint,tag,datetime.now(timezone.utc).isoformat()))
        return True, None
      finally:
        self.conn.commit()

  def record(self, account, key, response):
    payload = json.dumps(asdict(response), default=str)
    with self.lock, self.conn:
      self.conn.execute("UPDATE dispatches SET response=? WHERE account=? AND key=?", (payload,account,key))

  @staticmethod
  def restore(payload, response_type):
    payload = dict(payload)
    payload["average_price"] = Decimal(payload["average_price"])
    payload["timestamp_utc"] = datetime.fromisoformat(payload["timestamp_utc"])
    return response_type(**payload)

  def close(self):
    self.conn.close()

  def diagnostics(self, now: datetime | None = None, stuck_seconds: int = 300):
    """Read-only counters; legacy pending reservations with no timestamp fail closed."""
    now = now or datetime.now(timezone.utc)
    unknown = pending = stuck = 0
    with self.lock:
      rows = self.conn.execute("SELECT response, created_at_utc FROM dispatches").fetchall()
    for response, created in rows:
      if response is not None:
        if json.loads(response).get("status") == "UNKNOWN":
          unknown += 1
      else:
        pending += 1
        if created is None or not 0 <= (now - datetime.fromisoformat(created)).total_seconds() < stuck_seconds:
          stuck += 1
    return {"unknown": unknown, "pending": pending, "stuck": stuck, "total": len(rows)}
