"""The eligibility engine: a pure function over database facts.

It takes no free text and never sees the chat. The model can choose which order, how many units
and which reason to ask about. Everything else, including the amount, is decided here.
"""
import sqlite3
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Literal

from .money import inr, pct

Reason = Literal["change_of_mind", "defective", "damaged", "wrong_item", "cancel_before_dispatch"]
FAULT_REASONS = ("defective", "damaged", "wrong_item")

MANAGER_LIMIT = 50_000_00  # paise
NEW_FEE_FROM = date(2026, 10, 1)
OLD_FEE_BP, NEW_FEE_BP = 1500, 1000  # basis points


@dataclass
class Decision:
    outcome: Literal["eligible", "not_eligible", "escalate"]
    explanation: str
    citations: list[str]
    queue: str | None = None
    amount: int = 0  # paise. Only acted on when the outcome is "eligible"
    breakdown: dict = field(default_factory=dict)

    def public(self) -> dict:
        """What the model sees. Amounts are ready-made strings, so it has nothing to work out."""
        out = {"outcome": self.outcome, "explanation": self.explanation, "citations": self.citations}
        if self.queue:
            out["escalate_to"] = self.queue
        if self.breakdown:
            out["breakdown"] = self.breakdown
        if self.outcome == "eligible":
            out["refund_total"] = inr(self.amount)
        return out


def assess(conn: sqlite3.Connection, order_id: str, units: int | None, reason: Reason, today: date) -> Decision:
    """Load the facts and apply the rules. Rules that block come first."""
    order = conn.execute("SELECT o.*, a.tier, a.region, a.fraud_flag FROM orders o "
                         "JOIN accounts a ON a.id = o.account_id WHERE o.id = ?", (order_id,)).fetchone()
    if order is None:
        return Decision("not_eligible", f"No order {order_id} exists. Ask for a correct order ID.", [])

    # 1. One refund per order, before anything else.
    live = conn.execute("SELECT status FROM refunds WHERE order_id=? AND status<>'failed'", (order_id,)).fetchone()
    if live and live["status"] == "succeeded":
        return Decision("not_eligible", "This order has already been refunded once. A second refund is not allowed.",
                        ["Refund Policy §5"])
    if live:
        return Decision("escalate", "An earlier refund on this order has no confirmed result yet, so a new one is blocked.",
                        ["Refund Policy §5", "Refund Payment SOP §4"], "Payments Operations")

    # 2. Risk rules. No tier, region or note overrides them.
    if order["fraud_flag"]:
        return Decision("escalate", "This account needs a manual review before any refund.",
                        ["Fraud Escalation §1"], "Risk Team")
    since = (today - timedelta(days=90)).isoformat()
    recent = conn.execute("SELECT COUNT(*) FROM refunds r JOIN orders o ON o.id=r.order_id WHERE o.account_id=? "
                          "AND r.status='succeeded' AND r.created_on>=?", (order["account_id"], since)).fetchone()[0]
    if recent >= 3:
        return Decision("escalate", f"The account has {recent} completed refunds in the last 90 days, so it needs a manual review.",
                        ["Fraud Escalation §2"], "Risk Team")

    units = order["units"] if units is None else units
    if not 1 <= units <= order["units"]:
        return Decision("not_eligible", f"The order has {order['units']} unit(s), so {units} cannot be refunded.", [])
    whole_order = units == order["units"]

    # 3. Orders that are not delivered yet.
    if order["status"] == "cancelled":
        return Decision("not_eligible", "The order is already cancelled.", [])
    if order["status"] == "in_transit":
        return Decision("not_eligible", "The order is in transit. It cannot be cancelled, but it can be returned after delivery.",
                        ["Order Cancellation §2"])
    if order["status"] == "processing":
        if not whole_order:
            return Decision("not_eligible", "Only the whole order can be cancelled before dispatch.", ["Order Cancellation §3"])
        return _priced(order, units, 0, order["shipping_fee"], ["Order Cancellation §1"],
                       "The order has not been dispatched, so it can be cancelled for a full refund including shipping.")

    # 4. Delivered orders.
    if reason == "cancel_before_dispatch":
        reason = "change_of_mind"  # too late to cancel, so treat it as an ordinary return
    days = (today - date.fromisoformat(order["delivered_on"])).days
    fault = reason in FAULT_REASONS
    cites: list[str] = []

    if fault and order["inspection"] != reason:
        cite = "Refund Policy §3" if reason == "defective" else "Damaged and Wrong Items §1"
        return Decision("escalate", f"There is no inspection record confirming that the item is {reason.replace('_', ' ')}. "
                        "It must be confirmed before a fee-free refund.", [cite], "Returns Desk",
                        breakdown={"days_since_delivery": days})

    eu_withdrawal = order["region"] == "EU" and days <= 14
    if order["final_sale"] and not fault:
        if not eu_withdrawal:
            return Decision("not_eligible", "The item is final sale and cannot be returned for change of mind.",
                            ["Refund Policy §4"], breakdown={"days_since_delivery": days})
        cites += ["Refund Policy §4", "Regional Exceptions §1"]

    window, window_cite = 30, "Refund Policy §1"
    if order["tier"] == "enterprise":
        window, window_cite = 45, "Account Tier Rules §1"
    if fault and order["region"] == "AU":
        window, window_cite = 60, "Regional Exceptions §2"
    cites.append(window_cite)
    if days > window:
        facts = {"days_since_delivery": days, "return_window_days": window}
        # 12 calendar months, matched on year and month and day.
        delivered = date.fromisoformat(order["delivered_on"])
        in_warranty = (today.year - delivered.year) * 12 + today.month - delivered.month - (today.day < delivered.day) < 12
        if fault and in_warranty:
            return Decision("escalate", "The return window has closed. A confirmed defect is repaired or replaced under warranty.",
                            [window_cite, "Warranty §2"], "Warranty Desk", breakdown=facts)
        return Decision("not_eligible", f"Delivered {days} days ago, which is outside the {window} day return window.",
                        [window_cite], breakdown=facts)

    # 5. Restocking fee.
    fee_bp = 0
    if fault:
        cites.append("Refund Policy §3" if reason == "defective" else "Damaged and Wrong Items §2")
        why = "The fault is confirmed, so there is no restocking fee."
    elif order["tier"] == "enterprise":
        why = "Enterprise accounts pay no restocking fee."
        if days > 14:
            cites += ["Refund Policy §2", "Account Tier Rules §4"]
    else:
        plus = order["tier"] == "plus"
        free_days = 21 if plus else 14
        cites.append("Account Tier Rules §2" if plus else "Refund Policy §2")
        if days <= free_days:
            why = f"The return is within the {free_days} day fee-free period."
        else:
            new_rule = date.fromisoformat(order["placed_on"]) >= NEW_FEE_FROM
            fee_bp = NEW_FEE_BP if new_rule else OLD_FEE_BP
            cites.append("Addendum 2026-10 §1")
            why = (f"The return is after the {free_days} day fee-free period, and the order was placed "
                   f"{'on or after' if new_rule else 'before'} 1 October 2026, so the fee is {fee_bp // 100}%.")

    # 6. Shipping charge.
    late = (date.fromisoformat(order["delivered_on"]) - date.fromisoformat(order["promised_on"])).days > 3
    shipping = 0
    if whole_order and fault:
        shipping = order["shipping_fee"]
    elif whole_order and late:
        shipping = order["shipping_fee"]
        cites.append("Shipping and SLA §3")
        why += " The delivery was late, so the shipping charge is refunded."
    elif order["shipping_fee"]:
        cites.append("Refund Policy §6")
        why += " The shipping charge is not refunded."

    return _priced(order, units, fee_bp, shipping, cites, why, days, window)


def _priced(order, units: int, fee_bp: int, shipping: int, cites: list[str], why: str,
            days: int | None = None, window: int | None = None) -> Decision:
    goods = order["unit_price"] * units
    fee = pct(goods, fee_bp)
    total = goods - fee + shipping
    breakdown = {"units": units, "unit_price": inr(order["unit_price"]), "item_total": inr(goods),
                 "restocking_fee_percent": f"{fee_bp // 100}%", "restocking_fee": inr(fee),
                 "shipping_charge_refunded": inr(shipping) if shipping else "none", "refund_total": inr(total)}
    if days is not None:
        breakdown |= {"days_since_delivery": days, "return_window_days": window}
    cites = list(dict.fromkeys(cites))
    if total > MANAGER_LIMIT:
        return Decision("escalate", f"The refund would be {inr(total)}. Refunds above {inr(MANAGER_LIMIT)} need a manager.",
                        ["Refund Policy §7", *cites], "Finance Manager", total, breakdown)
    return Decision("eligible", why, cites, None, total, breakdown)
