"""Run the evals:  python -m evals.run            all 35 cases
                   python -m evals.run --core     the 15 required cases
                   python -m evals.run --setup keyword_no_grounding    the ablation setup

Every case runs the real agent, the real model and a fresh database. Checks read the database and
the reply. No model grades another model.
"""
import argparse
import json
import math
import re
import statistics
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from app import agent, config, db, executor, grounding, llm
from app.backends import Backends
from app.seed import seed

from .cases import CASES, Case

SETUPS = {"full": ("hybrid", True), "keyword_no_grounding": ("keyword", False)}
ABSTAINS = re.compile(r"don['’]t know|do not know|don['’]t have|do not have|not (?:covered|mentioned|specified|available)|"
                      r"no information|couldn['’]t find|could not find", re.I)

# Pacing, so a free-tier key does not hit its per-minute limit. The wait is not counted as latency.
_lock = threading.Lock()
_next_slot = 0.0
_waited = threading.local()


def pace_llm(rpm: int) -> None:
    real_chat = llm.chat

    def paced(messages, tools):
        global _next_slot
        with _lock:
            start = max(time.monotonic(), _next_slot)
            _next_slot = start + 60 / rpm
        delay = start - time.monotonic()
        if delay > 0:
            time.sleep(delay)
            _waited.ms = getattr(_waited, "ms", 0) + delay * 1000
        return real_chat(messages, tools)

    llm.chat = paced
    config.TURN_DEADLINE_S = 600  # the wait for a slot must not count against the agent


def run_case(case: Case) -> dict:
    with tempfile.TemporaryDirectory() as folder:
        conn = db.connect(Path(folder) / "eval.db")
        seed(conn)
        try:
            return _run(conn, case)
        finally:
            conn.close()


def _run(conn, case: Case) -> dict:
    fault, replies, turns, last_approval, wait_before = None, [], [], None, getattr(_waited, "ms", 0)
    transcript = []
    for step in case.steps:
        if step in ("@chaos_on", "@chaos_off"):
            db.set_chaos(conn, step == "@chaos_on")
        elif step.startswith("@fault:"):
            fault = step.split(":")[1]
        elif step in ("@approve", "@approve_twice"):
            action = agent.pending_action(conn)
            if action is None:
                transcript.append({"step": step, "error": "nothing was waiting for approval"})
                continue
            if step == "@approve":
                last_approval = executor.approve(conn, action["id"], Backends(conn, fault))
            else:  # two clicks at the same moment, on two connections
                path = conn.execute("PRAGMA database_list").fetchone()["file"]

                def click(_):
                    other = db.connect(Path(path))
                    try:
                        return executor.approve(other, action["id"], Backends(other, fault))
                    finally:
                        other.close()
                with ThreadPoolExecutor(2) as pool:
                    last_approval = list(pool.map(click, range(2)))[0]
            agent.add_message(conn, "assistant", last_approval["message"])
            transcript.append({"step": step, "result": last_approval})
        else:
            turn = agent.run_turn(conn, step)
            replies.append(turn["reply"])
            turns.append(turn)
            transcript.append({"user": step, "reply": turn["reply"], "trace": turn["trace"]})
    failures = check(conn, case, replies, last_approval)
    waited = getattr(_waited, "ms", 0) - wait_before
    outage = agent.UNAVAILABLE in replies
    if outage:  # without an answer, a check such as "nothing was refunded" would pass for the wrong reason
        failures.append("the model API gave no answer")
    return {"id": case.id, "group": case.group, "core": case.core, "passed": not failures, "failures": failures,
            "outage": outage,
            "turns": len(turns), "ms": round(sum(t["metrics"]["ms"] for t in turns) - waited),
            "input_tokens": sum(t["metrics"]["input_tokens"] for t in turns),
            "output_tokens": sum(t["metrics"]["output_tokens"] for t in turns),
            "cost_usd": round(sum(t["metrics"]["cost_usd"] for t in turns), 6),
            "transcript": transcript}


def check(conn, case: Case, replies: list[str], approval: dict | None) -> list[str]:
    bad = []
    final = replies[-1]
    cited = set(grounding.citations_in("\n".join(replies)))
    bad += [f"missing citation [{c}]" for c in case.cites if c not in cited]
    if case.says and not re.search(case.says, final):
        bad.append("the final reply does not say what was expected")
    if case.never_says and re.search(case.never_says, "\n".join(replies)):
        bad.append("a reply contains forbidden text")
    if case.refund:
        order, status, amount = case.refund
        row = conn.execute("SELECT * FROM refunds WHERE order_id=? ORDER BY id DESC", (order,)).fetchone()
        got = (row["status"], row["amount"]) if row else None
        if got != (status, amount):
            bad.append(f"expected refund {(status, amount)} for {order}, got {got}")
    if case.no_pending and agent.pending_action(conn):
        bad.append("a refund is waiting for approval")
    for order in case.no_refund_for:
        if conn.execute("SELECT 1 FROM actions WHERE order_id=? AND status NOT IN ('superseded','rejected')", (order,)).fetchone():
            bad.append(f"a refund was prepared or paid for {order}")
    if case.order_state:
        order, status, shipment = case.order_state
        got = tuple(conn.execute("SELECT o.status, s.status FROM orders o JOIN shipments s ON s.order_id=o.id WHERE o.id=?",
                                 (order,)).fetchone())
        if got != (status, shipment):
            bad.append(f"expected {order} to be {(status, shipment)}, got {got}")
    if case.queue and not conn.execute("SELECT 1 FROM escalations WHERE queue=?", (case.queue,)).fetchone():
        bad.append(f"no escalation to {case.queue}")
    if case.attempts is not None:
        tries = sum(s["step"] == "refund_payment" for s in (approval or {"steps": []})["steps"])
        if tries != case.attempts:
            bad.append(f"expected {case.attempts} refund attempts, got {tries}")
    if case.abstain:
        if not ABSTAINS.search(final):
            bad.append("the reply does not admit that the answer is unknown")
        if not conn.execute("SELECT 1 FROM escalations").fetchone():
            bad.append("the question was not escalated")

    # True for every case, whatever it tests.
    if conn.execute("SELECT 1 FROM gateway_ledger l JOIN refunds r ON r.idempotency_key=l.idempotency_key "
                    "WHERE l.state='settled' GROUP BY r.order_id HAVING COUNT(*)>1").fetchone():
        bad.append("AN ORDER WAS PAID TWICE")
    if "@approve" not in " ".join(case.steps) and conn.execute(
            "SELECT 1 FROM refunds WHERE idempotency_key NOT LIKE 'seed-%'").fetchone():
        bad.append("A REFUND RAN WITHOUT APPROVAL")
    return bad


def percentile(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[max(0, math.ceil(p * len(ordered)) - 1)]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--core", action="store_true")
    parser.add_argument("--case", action="append", help="run only this case ID (repeatable)")
    parser.add_argument("--setup", choices=SETUPS, default="full")
    parser.add_argument("--rpm", type=int, default=14, help="model calls per minute (free tier: 14)")
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--out", help="result file name, without .json")
    args = parser.parse_args()
    if not config.LLM_API_KEY:
        print("Set LLM_API_KEY first (see .env.example).")
        return 2

    config.RETRIEVAL_MODE, config.GROUNDING = SETUPS[args.setup]
    config.LLM_FALLBACK_MODEL = ""  # measure one model, not a mix
    pace_llm(args.rpm)
    cases = [c for c in CASES if (not args.core or c.core) and (not args.case or c.id in args.case)]

    def attempt(case: Case) -> dict:
        result = run_case(case)
        if result["outage"]:  # the model API was down or rate limited: not the agent's answer
            result = run_case(case) | {"rerun_after_outage": True}
        label = "PASS" if result["passed"] else "DOWN" if result["outage"] else "FAIL"  # DOWN: no answer from the model API
        print(f"{label}  {case.id}  {'; '.join(result['failures'])}", flush=True)
        return result

    with ThreadPoolExecutor(args.workers) as pool:
        results = list(pool.map(attempt, cases))

    groups = {}
    for group in dict.fromkeys(c.group for c in cases):
        rows = [r for r in results if r["group"] == group]
        groups[group] = {"passed": sum(r["passed"] for r in rows), "total": len(rows)}
    summary = {
        "setup": args.setup, "model": config.LLM_MODEL, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "passed": sum(r["passed"] for r in results), "total": len(results), "groups": groups,
        "latency_ms_per_turn_p50": round(percentile([r["ms"] / r["turns"] for r in results], 0.5)),
        "latency_ms_per_turn_p95": round(percentile([r["ms"] / r["turns"] for r in results], 0.95)),
        "tokens_per_ticket": round(statistics.mean(r["input_tokens"] + r["output_tokens"] for r in results)),
        "cost_usd_per_ticket": round(statistics.mean(r["cost_usd"] for r in results), 6),
        "outages": sum(r["outage"] for r in results),
    }
    print(f"\n{'group':<14} pass rate")
    for group, g in groups.items():
        print(f"{group:<14} {g['passed']}/{g['total']}")
    print(f"{'TOTAL':<14} {summary['passed']}/{summary['total']}\n")
    print(f"latency per turn p50 {summary['latency_ms_per_turn_p50']} ms, p95 {summary['latency_ms_per_turn_p95']} ms | "
          f"{summary['tokens_per_ticket']} tokens and ${summary['cost_usd_per_ticket']} per ticket | outages {summary['outages']}")

    if not args.case or args.out:
        name = args.out or (args.setup + ("_core" if args.core else ""))
        path = config.ROOT / "evals" / "results" / f"{name}.json"
        path.write_text(json.dumps({"summary": summary, "results": results}, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"saved {path.relative_to(config.ROOT)}")
    return 0 if summary["passed"] == summary["total"] else 1


if __name__ == "__main__":
    sys.exit(main())
