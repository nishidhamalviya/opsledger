import sqlite3
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from app import db, executor
from app.backends import Backends


def staged(conn, order="ORD-1001", reason="change_of_mind"):
    _, action = executor.stage(conn, order, None, reason)
    return action


def paid(conn, order):
    return conn.execute("SELECT COUNT(*) FROM gateway_ledger l JOIN refunds r USING (idempotency_key) "
                        "WHERE r.order_id=? AND l.state='settled'", (order,)).fetchone()[0]


def order_state(conn, order):
    return tuple(conn.execute("SELECT o.status, s.status FROM orders o JOIN shipments s ON s.order_id=o.id WHERE o.id=?",
                              (order,)).fetchone())


def test_staging_changes_no_order_and_pays_nothing(conn):
    staged(conn, "ORD-1015")
    assert order_state(conn, "ORD-1015") == ("processing", "label_created")
    assert paid(conn, "ORD-1015") == 0


def test_twenty_clicks_at_once_pay_once(conn):
    action = staged(conn)
    path = Path(conn.execute("PRAGMA database_list").fetchone()["file"])

    def click(_):
        c = db.connect(path)
        try:
            return executor.approve(c, action["id"])["status"]
        finally:
            c.close()

    with ThreadPoolExecutor(20) as pool:
        statuses = list(pool.map(click, range(20)))
    assert set(statuses) <= {"succeeded", "executing"} and "succeeded" in statuses
    assert paid(conn, "ORD-1001") == 1


def test_repeat_approval_returns_the_first_result(conn):
    action = staged(conn)
    first = executor.approve(conn, action["id"])
    again = executor.approve(conn, action["id"])
    assert again["replayed"] and again["message"] == first["message"]
    assert paid(conn, "ORD-1001") == 1


def test_database_refuses_a_second_live_refund(conn):
    executor.approve(conn, staged(conn)["id"])
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO refunds (order_id, units, amount, status, idempotency_key, created_on) "
                     "VALUES ('ORD-1001',1,1,'processing','another-key','2026-12-30')")


def test_new_request_voids_the_old_popup(conn):
    old = staged(conn, "ORD-1001")
    staged(conn, "ORD-1002")
    assert executor.approve(conn, old["id"])["status"] == "superseded"
    assert paid(conn, "ORD-1001") == 0


def test_rejected_action_cannot_be_approved(conn):
    action = staged(conn)
    executor.reject(conn, action["id"])
    assert executor.approve(conn, action["id"])["status"] == "rejected"
    assert paid(conn, "ORD-1001") == 0


def test_rules_run_again_at_approval(conn):
    action = staged(conn)
    conn.execute("UPDATE accounts SET fraud_flag=1 WHERE id='ACC-01'")
    assert executor.approve(conn, action["id"])["status"] == "failed"
    assert paid(conn, "ORD-1001") == 0


def test_503_is_retried_then_succeeds(conn):
    db.set_chaos(conn, True)
    result = executor.approve(conn, staged(conn, "ORD-9001")["id"])
    assert result["status"] == "succeeded"
    assert [s["ok"] for s in result["steps"]] == [False, False, True]
    assert paid(conn, "ORD-9001") == 1


def test_timeout_reinstates_the_shipment_and_escalates(conn):
    db.set_chaos(conn, True)
    result = executor.approve(conn, staged(conn, "ORD-9002", "cancel_before_dispatch")["id"])
    assert result["status"] == "failed" and "reinstated" in result["message"]
    assert order_state(conn, "ORD-9002") == ("processing", "label_created")
    assert conn.execute("SELECT queue FROM escalations").fetchone()["queue"] == "Payments Operations"
    # The key is void, so a late retry of the same request can never pay.
    Backends(conn).conn.execute("UPDATE settings SET value='off'")
    action = conn.execute("SELECT * FROM actions").fetchone()
    Backends(conn).refund("ORD-9002", action["amount"], action["idempotency_key"])
    assert paid(conn, "ORD-9002") == 0


def test_timeout_after_the_money_moved_counts_as_paid(conn):
    result = executor.approve(conn, staged(conn)["id"], Backends(conn, "timeout_after_paying"))
    assert result["status"] == "succeeded" and paid(conn, "ORD-1001") == 1


def test_unknown_outcome_locks_the_order(conn):
    result = executor.approve(conn, staged(conn)["id"], Backends(conn, "timeout_and_close_down"))
    assert result["status"] == "unknown"
    decision, action = executor.stage(conn, "ORD-1001", None, "change_of_mind")
    assert decision.outcome == "escalate" and action is None


def test_failed_undo_is_reported(conn):
    result = executor.approve(conn, staged(conn, "ORD-1015", "cancel_before_dispatch")["id"],
                              Backends(conn, "timeout_and_reinstate_down"))
    assert result["status"] == "failed" and "still cancelled" in result["message"]
    assert conn.execute("SELECT COUNT(*) FROM escalations").fetchone()[0] == 1


def test_carrier_failure_stops_before_any_payment(conn):
    result = executor.approve(conn, staged(conn, "ORD-1015", "cancel_before_dispatch")["id"], Backends(conn, "carrier_down"))
    assert result["status"] == "failed" and paid(conn, "ORD-1015") == 0
    assert order_state(conn, "ORD-1015") == ("processing", "label_created")


def test_action_left_by_a_crash_is_locked_and_escalated(conn):
    action = staged(conn)
    conn.execute("UPDATE actions SET status='executing', updated_at='2026-01-01T00:00:00+00:00' WHERE id=?", (action["id"],))
    conn.execute("INSERT INTO refunds (order_id, units, amount, status, idempotency_key, created_on) VALUES "
                 "('ORD-1001',1,499900,'processing',?,'2026-12-30')", (action["idempotency_key"],))
    executor.recover_stuck(conn)
    assert executor.get_action(conn, action["id"])["status"] == "unknown"
    assert conn.execute("SELECT COUNT(*) FROM escalations").fetchone()[0] == 1
