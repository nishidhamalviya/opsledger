"""Staging, approval and execution of refunds. The only module that moves money.

    stage()    the model can reach this. It writes a pending action and changes nothing else.
    approve()  only the confirmation click can reach this. The model has no tool for it.

Every path out of approve() ends in succeeded, failed (undone and escalated) or unknown (order
locked and escalated). None of them is silent.
"""
import json
import random
import sqlite3
import time
import uuid
from datetime import datetime, timedelta, timezone

from . import config
from .backends import Backends, GatewayTimeout, TransientError
from .db import audit, escalate, now, transaction
from .money import inr
from .rules import Decision, assess

MAX_ATTEMPTS = 3
BACKOFF_S = 0.3
STUCK_AFTER_S = 60


class NotFound(Exception):
    pass


def stage(conn: sqlite3.Connection, order_id: str, units: int | None, reason: str) -> tuple[Decision, sqlite3.Row | None]:
    """Run the rules and, if they allow it, save an action for the operator to approve."""
    with transaction(conn):
        decision = assess(conn, order_id, units, reason, config.TODAY)
        # Only the latest request can be approved. An older pop-up becomes void.
        conn.execute("UPDATE actions SET status='superseded', updated_at=? WHERE status='pending'", (now(),))
        if decision.outcome != "eligible":
            return decision, None
        action_id = uuid.uuid4().hex
        conn.execute("INSERT INTO actions VALUES (?,?,?,?,?,?,'pending','',?,?)",
                     (action_id, order_id, decision.breakdown["units"], reason, decision.amount,
                      f"refund-{uuid.uuid4().hex}", now(), now()))
        audit(conn, "action_staged", action_id=action_id, order_id=order_id, amount=decision.amount)
    return decision, get_action(conn, action_id)


def get_action(conn: sqlite3.Connection, action_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM actions WHERE id=?", (action_id,)).fetchone()
    if row is None:
        raise NotFound(action_id)
    return row


def withdraw_pending(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE actions SET status='superseded', updated_at=? WHERE status='pending'", (now(),))


def reject(conn: sqlite3.Connection, action_id: str) -> dict:
    get_action(conn, action_id)
    result = _result("rejected", "You declined the refund. Nothing was changed.", [])
    changed = conn.execute("UPDATE actions SET status='rejected', result=?, updated_at=? WHERE id=? AND status='pending'",
                           (json.dumps(result), now(), action_id)).rowcount
    if changed:
        audit(conn, "action_rejected", action_id=action_id)
    return _replay(get_action(conn, action_id), first=bool(changed))


def approve(conn: sqlite3.Connection, action_id: str, backends: Backends | None = None) -> dict:
    """Execute an action at most once. A repeat call returns the first result again."""
    backends = backends or Backends(conn)
    get_action(conn, action_id)

    with transaction(conn):
        # Claim it. Two clicks race for this one UPDATE and only one can change the row.
        claimed = conn.execute("UPDATE actions SET status='executing', updated_at=? WHERE id=? AND status='pending'",
                               (now(), action_id)).rowcount
        action = get_action(conn, action_id)
        if claimed:
            # The world may have changed since the pop-up opened, so check the rules again.
            decision = assess(conn, action["order_id"], action["units"], action["reason"], config.TODAY)
            if decision.outcome != "eligible" or decision.amount != action["amount"]:
                return_now = _result("failed", "The order changed after this refund was prepared, so it was not executed. "
                                     "Nothing was changed. Please ask again.", [])
                _finish(conn, action, "failed", return_now)
                return return_now
            conn.execute("INSERT INTO refunds (order_id, units, amount, status, idempotency_key, created_on) "
                         "VALUES (?,?,?,'processing',?,?)", (action["order_id"], action["units"], action["amount"],
                                                             action["idempotency_key"], config.TODAY.isoformat()))
            audit(conn, "refund_started", action_id=action_id, order_id=action["order_id"])
    if not claimed:
        return _replay(action, first=False)
    return _execute(conn, action, backends)


def _execute(conn: sqlite3.Connection, action: sqlite3.Row, backends: Backends) -> dict:
    order_id, amount, key = action["order_id"], action["amount"], action["idempotency_key"]
    before_dispatch = conn.execute("SELECT status FROM orders WHERE id=?", (order_id,)).fetchone()["status"] == "processing"
    steps: list[dict] = []

    if before_dispatch:
        ok, _ = _with_retries(steps, "cancel_shipment", lambda: backends.cancel_shipment(order_id))
        if not ok:
            return _fail(conn, action, backends, steps, undo_shipment=True)

    ok, uncertain = _with_retries(steps, "refund_payment", lambda: backends.refund(order_id, amount, key))
    if not ok and uncertain:
        # A timeout is not a "no". Ask the gateway for a final answer before undoing anything.
        state = None

        def close() -> None:
            nonlocal state
            state = backends.close(order_id, amount, key)

        settled_known, _ = _with_retries(steps, "confirm_with_gateway", close)
        if not settled_known:
            return _unknown(conn, action, steps)
        ok = state == "settled"
    if not ok:
        return _fail(conn, action, backends, steps, undo_shipment=before_dispatch)
    return _succeed(conn, action, steps, before_dispatch)


def _with_retries(steps: list[dict], name: str, call) -> tuple[bool, bool]:
    """Run a backend call up to MAX_ATTEMPTS times. Returns (worked, outcome_uncertain)."""
    uncertain = False
    for attempt in range(1, MAX_ATTEMPTS + 1):
        started = time.perf_counter()
        try:
            call()
            error = None
        except TransientError as exc:
            error = str(exc)
        except GatewayTimeout as exc:
            error, uncertain = str(exc), True
        steps.append({"step": name, "attempt": attempt, "ok": error is None, "error": error,
                      "ms": round((time.perf_counter() - started) * 1000)})
        if error is None:
            return True, False
        if attempt < MAX_ATTEMPTS:
            wait = BACKOFF_S * 2 ** (attempt - 1) + random.uniform(0, 0.1)
            steps[-1]["backoff_ms"] = round(wait * 1000)
            time.sleep(wait)
    return False, uncertain


def _succeed(conn, action, steps, before_dispatch: bool) -> dict:
    message = f"Refund of {inr(action['amount'])} for {action['order_id']} is complete."
    if before_dispatch:
        message += " The order and its shipment were cancelled."
    message += " The money reaches the customer in 5 to 7 business days [Refund Payment SOP §2]."
    result = _result("succeeded", message, steps)
    with transaction(conn):
        conn.execute("UPDATE refunds SET status='succeeded' WHERE idempotency_key=?", (action["idempotency_key"],))
        if before_dispatch:
            conn.execute("UPDATE orders SET status='cancelled' WHERE id=?", (action["order_id"],))
        _finish(conn, action, "succeeded", result)
    return result


def _fail(conn, action, backends, steps, undo_shipment: bool) -> dict:
    """No money moved. Undo the shipment step and hand the case to a person."""
    order_id = action["order_id"]
    message = f"The refund for {order_id} did not go through and no money was moved."
    if undo_shipment:
        undone, _ = _with_retries(steps, "reinstate_shipment", lambda: backends.reinstate_shipment(order_id))
        message += (" The shipment was reinstated, so the order is back to how it was." if undone else
                    " The shipment is still cancelled because the carrier did not respond, and a person has to reinstate it.")
    message += " I escalated it to Payments Operations [Refund Payment SOP §4]."
    result = _result("failed", message, steps)
    with transaction(conn):
        conn.execute("UPDATE refunds SET status='failed' WHERE idempotency_key=?", (action["idempotency_key"],))
        escalate(conn, "Payments Operations", message, order_id)
        _finish(conn, action, "failed", result)
    return result


def _unknown(conn, action, steps) -> dict:
    """Nobody can say whether the money moved. Lock the order: undoing or retrying could both be wrong."""
    message = (f"The payment gateway did not confirm the refund for {action['order_id']}. The order is locked against any "
               "further refund, and I escalated it to Payments Operations to check by hand [Refund Payment SOP §4].")
    result = _result("unknown", message, steps)
    with transaction(conn):
        conn.execute("UPDATE refunds SET status='unknown' WHERE idempotency_key=?", (action["idempotency_key"],))
        escalate(conn, "Payments Operations", message, action["order_id"])
        _finish(conn, action, "unknown", result)
    return result


def recover_stuck(conn: sqlite3.Connection) -> None:
    """If the server died while executing, settle that action the next time the session is used."""
    cutoff = (datetime.now(timezone.utc) - timedelta(seconds=STUCK_AFTER_S)).isoformat(timespec="seconds")
    for action in conn.execute("SELECT * FROM actions WHERE status='executing' AND updated_at < ?", (cutoff,)).fetchall():
        _unknown(conn, action, [{"step": "recovered_after_restart", "attempt": 1, "ok": False,
                                 "error": "the server stopped during execution", "ms": 0}])


def _result(status: str, message: str, steps: list[dict]) -> dict:
    return {"status": status, "message": message, "steps": steps}


def _finish(conn, action, status: str, result: dict) -> None:
    conn.execute("UPDATE actions SET status=?, result=?, updated_at=? WHERE id=?",
                 (status, json.dumps(result, ensure_ascii=False), now(), action["id"]))
    audit(conn, f"action_{status}", action_id=action["id"], order_id=action["order_id"])


def _replay(action: sqlite3.Row, first: bool) -> dict:
    if action["result"]:
        return json.loads(action["result"]) | {"replayed": not first}
    message = ("This refund is already being processed." if action["status"] == "executing"
               else "This request was replaced by a newer one, so it was not executed.")
    return _result(action["status"], message, []) | {"replayed": True}
