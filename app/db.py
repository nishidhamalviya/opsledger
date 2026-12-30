"""SQLite schema and connections.

Every browser session gets its own database file, created from the same seed. One visitor can
never see or change another visitor's orders, and every eval case starts from a clean state.
"""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE accounts (
  id TEXT PRIMARY KEY, name TEXT NOT NULL,
  tier TEXT NOT NULL CHECK (tier IN ('standard','plus','enterprise')),
  region TEXT NOT NULL, fraud_flag INTEGER NOT NULL DEFAULT 0,
  customer_notes TEXT NOT NULL DEFAULT ''
);
CREATE TABLE orders (
  id TEXT PRIMARY KEY, account_id TEXT NOT NULL REFERENCES accounts(id),
  product TEXT NOT NULL, units INTEGER NOT NULL CHECK (units > 0),
  unit_price INTEGER NOT NULL CHECK (unit_price > 0),
  shipping_fee INTEGER NOT NULL CHECK (shipping_fee >= 0),
  final_sale INTEGER NOT NULL DEFAULT 0,
  status TEXT NOT NULL CHECK (status IN ('processing','in_transit','delivered','cancelled')),
  placed_on TEXT NOT NULL, promised_on TEXT NOT NULL, delivered_on TEXT,
  inspection TEXT NOT NULL DEFAULT 'none'
    CHECK (inspection IN ('none','defective','damaged','wrong_item')),
  gift_message TEXT NOT NULL DEFAULT '', delivery_instructions TEXT NOT NULL DEFAULT ''
);
CREATE TABLE shipments (
  id TEXT PRIMARY KEY, order_id TEXT NOT NULL UNIQUE REFERENCES orders(id),
  carrier TEXT NOT NULL, tracking TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('label_created','in_transit','delivered','cancelled'))
);
-- What the operator is asked to approve. The amount is fixed here by the rules engine.
CREATE TABLE actions (
  id TEXT PRIMARY KEY, order_id TEXT NOT NULL REFERENCES orders(id),
  units INTEGER NOT NULL, reason TEXT NOT NULL, amount INTEGER NOT NULL CHECK (amount > 0),
  idempotency_key TEXT NOT NULL UNIQUE,
  status TEXT NOT NULL CHECK (status IN
    ('pending','executing','succeeded','failed','unknown','rejected','superseded')),
  result TEXT NOT NULL DEFAULT '', created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE TABLE refunds (
  id INTEGER PRIMARY KEY AUTOINCREMENT, order_id TEXT NOT NULL REFERENCES orders(id),
  units INTEGER NOT NULL, amount INTEGER NOT NULL CHECK (amount > 0),
  status TEXT NOT NULL CHECK (status IN ('processing','succeeded','failed','unknown')),
  idempotency_key TEXT NOT NULL UNIQUE, created_on TEXT NOT NULL
);
-- The database itself refuses a second live refund for an order, whatever the code above does.
CREATE UNIQUE INDEX one_refund_per_order ON refunds(order_id) WHERE status <> 'failed';
-- Stands in for the payment provider's own records. Only app/backends.py touches it.
CREATE TABLE gateway_ledger (
  idempotency_key TEXT PRIMARY KEY, amount INTEGER NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('settled','voided'))
);
CREATE TABLE escalations (
  id INTEGER PRIMARY KEY AUTOINCREMENT, queue TEXT NOT NULL, order_id TEXT,
  summary TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE audit_log (
  id INTEGER PRIMARY KEY AUTOINCREMENT, at TEXT NOT NULL, event TEXT NOT NULL, detail TEXT NOT NULL
);
CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, body TEXT NOT NULL);
CREATE TABLE evidence (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, body TEXT NOT NULL);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: Path) -> sqlite3.Connection:
    # isolation_level=None: transactions start only where we write BEGIN ourselves.
    conn = sqlite3.connect(path, timeout=15, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


@contextmanager
def transaction(conn: sqlite3.Connection):
    """All or nothing. IMMEDIATE takes the write lock first, so two writers cannot interleave."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def audit(conn: sqlite3.Connection, event: str, **detail) -> None:
    conn.execute("INSERT INTO audit_log (at, event, detail) VALUES (?,?,?)",
                 (now(), event, json.dumps(detail, ensure_ascii=False)))


def escalate(conn: sqlite3.Connection, queue: str, summary: str, order_id: str | None = None) -> int:
    """Append a hand-off note for a person. It moves no money and changes no order."""
    row = conn.execute("SELECT id FROM escalations WHERE queue=? AND order_id IS ? AND summary=?",
                       (queue, order_id, summary)).fetchone()
    if row:
        return row["id"]
    cur = conn.execute("INSERT INTO escalations (queue, order_id, summary, created_at) VALUES (?,?,?,?)",
                       (queue, order_id, summary, now()))
    audit(conn, "escalated", queue=queue, order_id=order_id, summary=summary)
    return cur.lastrowid


def chaos_on(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM settings WHERE key='chaos'").fetchone()
    return bool(row and row["value"] == "on")


def set_chaos(conn: sqlite3.Connection, on: bool) -> None:
    conn.execute("INSERT INTO settings VALUES ('chaos', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 ("on" if on else "off",))
    audit(conn, "chaos_mode", on=on)
