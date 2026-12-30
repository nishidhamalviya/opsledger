"""Simulated carrier and payment gateway, with the Chaos Mode faults.

They act like two outside services: they can fail, and the gateway keeps its own ledger. A real
gateway dedupes on the idempotency key in the same way.
"""
import sqlite3
from collections import Counter

from .db import chaos_on

CHAOS_503_ORDER = "ORD-9001"  # the refund call returns 503 twice, then works
CHAOS_TIMEOUT_ORDER = "ORD-9002"  # the shipment cancels, then every refund call times out


class TransientError(Exception):
    """503: the service did not do the work. Safe to retry."""


class GatewayTimeout(Exception):
    """No answer. The work may or may not have been done."""


class Backends:
    """One instance per execution. `fault` lets a test force a failure on any order."""

    def __init__(self, conn: sqlite3.Connection, fault: str | None = None):
        self.conn, self.fault, self.calls = conn, fault, Counter()

    def _fault_for(self, order_id: str) -> str | None:
        if self.fault:
            return self.fault
        if chaos_on(self.conn):
            return {CHAOS_503_ORDER: "503_twice", CHAOS_TIMEOUT_ORDER: "timeout"}.get(order_id)
        return None

    # Carrier. Both calls are idempotent: they set a state.
    def cancel_shipment(self, order_id: str) -> None:
        self.calls["cancel_shipment"] += 1
        if self._fault_for(order_id) == "carrier_down":
            raise TransientError("503 from carrier")
        self.conn.execute("UPDATE shipments SET status='cancelled' WHERE order_id=?", (order_id,))

    def reinstate_shipment(self, order_id: str) -> None:
        self.calls["reinstate_shipment"] += 1
        if self._fault_for(order_id) == "timeout_and_reinstate_down":
            raise TransientError("503 from carrier")
        self.conn.execute("UPDATE shipments SET status='label_created' WHERE order_id=?", (order_id,))

    # Payment gateway.
    def refund(self, order_id: str, amount: int, key: str) -> None:
        self.calls["refund"] += 1
        fault = self._fault_for(order_id)
        if fault == "503_twice" and self.calls["refund"] <= 2:
            raise TransientError("503 Service Unavailable from payment gateway")
        if fault in ("timeout", "timeout_and_close_down", "timeout_and_reinstate_down"):
            raise GatewayTimeout("payment gateway timed out")
        # The key is the primary key of the ledger, so a repeat call can never pay twice.
        self.conn.execute("INSERT OR IGNORE INTO gateway_ledger VALUES (?,?,'settled')", (key, amount))
        if fault == "timeout_after_paying":
            raise GatewayTimeout("payment gateway timed out")

    def close(self, order_id: str, amount: int, key: str) -> str:
        """Settle an uncertain refund for good. Returns 'settled' if the money moved. Otherwise it
        voids the key, so a late request can no longer go through, and returns 'voided'."""
        self.calls["close"] += 1
        if self._fault_for(order_id) == "timeout_and_close_down":
            raise GatewayTimeout("payment gateway timed out")
        self.conn.execute("INSERT OR IGNORE INTO gateway_ledger VALUES (?,?,'voided')", (key, amount))
        return self.conn.execute("SELECT state FROM gateway_ledger WHERE idempotency_key=?", (key,)).fetchone()["state"]
