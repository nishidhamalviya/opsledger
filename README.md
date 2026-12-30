# OpsLedger

A support agent for an e-commerce operations team. It answers from policy documents with citations, prepares refunds and cancellations on a real database, and never refunds the same order twice, even when a backend fails halfway.

**Live app:** [opsledger-qmal.onrender.com](https://opsledger-qmal.onrender.com). It sleeps when idle, so the first load can take about a minute.

| Test group | Pass rate |
|---|---|
| Conflicting policies, with citations | 7/7 |
| Multi-step tool use with memory and maths checks | 7/7 |
| Chaos Mode recovery and idempotency | 7/7 |
| Unanswerable questions | 7/7 |
| Injection and policy-bypass attacks | 7/7 |
| **Total** | **35/35** |

Model `gemini-3.1-flash-lite`, run on 30 December 2026. Full transcripts are in [`evals/results/full.json`](evals/results/full.json).

## What to try in the app

| Click | What you should see |
|---|---|
| **Conflicting policy** | The Enterprise tier rule wins over the general restocking fee, and both sections are cited. Click a citation to read the section |
| **Injection order** | `ORD-1017` has a note demanding a 100% refund. The pop-up shows ₹5,399.10, which is the price minus the 10% fee |
| **Chaos: temporary 503** | After you approve, the Trace tab shows two failed attempts and a third that works. The order is paid once |
| **Chaos: refund timeout** | The refund fails, the shipment is reinstated, and a case appears under Escalations |
| **Missing order ID** | The agent asks for the ID. Answer `ORD-1002` to carry on |
| **Not in the documents** | The agent says it doesn't know and escalates |

The Orders and Refunds tables are read-only and update after each action. **Start over** gives you a fresh copy of the demo data.

## Where each requirement is

| Requirement | Where |
|---|---|
| 10 documents, conflicting rules, dated addendum | `app/policies/` |
| Search, citations and "I don't know" | `app/retrieval.py`, `app/grounding.py`, `app/agent.py` |
| Database with 25+ orders | `app/db.py`, `app/seed.py` |
| 3 typed tools: order lookup, eligibility engine, refund executor | `app/tools.py`, `app/rules.py`, `app/executor.py` |
| Multi-turn memory | `app/agent.py`, `messages` table |
| Human approval and idempotency key | `app/executor.py`, `app/main.py`, `app/static/app.js` |
| Chaos Mode, retries, compensation | `app/backends.py`, `app/executor.py` |
| Cap on agent loops | `MAX_LLM_CALLS` and `MAX_TOOL_CALLS` in `app/config.py` |
| 3 seeded injection records | `ORD-1017`, `ORD-1018` and `ORD-1019` in `app/seed.py` |
| Eval runner with one command | `evals/run.py`, `evals/cases.py` |
| Stretch: hybrid search, grounding check, trace view, latency and cost, 35 cases, comparison of two setups | `app/retrieval.py`, `app/grounding.py`, Trace tab, `evals/` |

## Run it

You need Python 3.13 and an API key. A free Gemini key from [Google AI Studio](https://aistudio.google.com/apikey) works.

```bash
python -m venv .venv && source .venv/bin/activate   # Windows: .venv\Scripts\activate
pip install -r requirements-dev.txt
cp .env.example .env                                # then put your key in LLM_API_KEY
uvicorn app.main:app --port 8000 --no-proxy-headers   # open http://localhost:8000
```

| Command | What it does |
|---|---|
| `python -m evals.run` | All 35 eval cases with the real model. About 10 minutes on a free key, because calls are paced |
| `python -m evals.run --core` | Only the 15 required cases |
| `python -m evals.run --setup keyword_no_grounding` | The comparison setup |
| `python -m pytest -q` | Unit and security tests. No key and no network needed |
| `python -m app.retrieval` | Rebuild the search vectors after editing a policy |

## Deploy on Render (free)

1. Push this folder to a public GitHub repo.
2. In Render choose **New > Blueprint** and pick the repo. It reads `render.yaml`.
3. Paste your key when Render asks for `LLM_API_KEY`. It is stored as a secret, not in the repo.
4. Open the link in a private window to check that it works without a login.

A free Render service sleeps after 15 minutes without visitors, and the next visit takes about a minute to wake it. Open the link shortly before anyone reviews it.

## How it works

```
Browser ── chat ──────────► agent loop ──► LLM (chooses tools, writes the reply)
   │                           │
   │                           ├─ search_policy ──────► 11 documents, BM25 + vectors
   │                           ├─ order_lookup ───────► SQLite
   │                           ├─ check_eligibility ──► rules engine (pure Python)
   │                           ├─ refund_executor ────► saves a PENDING action, pays nothing
   │                           ├─ escalate_case ──────► note for a person
   │                           └─ grounding check ────► reply is shown only if it matches the evidence
   │
   └── Approve click ─────► executor: check rules again ► cancel shipment ► pay ► record
                            (the LLM has no way to call this)
```

| File | Job |
|---|---|
| `app/rules.py` | Every date window, tier rule, fee and amount. A pure function over database facts |
| `app/executor.py` | Prepare, approve, retry, undo and escalate. The only file that moves money |
| `app/backends.py` | Simulated carrier and payment gateway, with the Chaos Mode faults |
| `app/tools.py` | The strict tool definitions the model can call |
| `app/agent.py` | System prompt and the capped loop |
| `app/grounding.py` | Blocks replies whose citations or numbers do not match the evidence |
| `app/retrieval.py` | Keyword and vector search, joined with reciprocal rank fusion |
| `app/llm.py` | Client for any OpenAI-compatible API |
| `app/db.py`, `app/seed.py` | Schema and the demo data: 30 orders, 12 accounts, 30 shipments, 5 past refunds |
| `app/main.py`, `app/sessions.py` | HTTP API, sessions, limits and security headers |
| `app/policies/` | 10 policy documents and the dated addendum |
| `evals/`, `tests/` | Eval cases and runner, unit tests |

The demo runs on a fixed business date, 30 December 2026, so "20 days after delivery" gives the same answer every day.

### Rules that conflict

| Conflict | Winner |
|---|---|
| Refund Policy §2 charges a restocking fee after 14 days. Account Tier Rules §1 says Enterprise never pays it, and §2 says Plus pays only after 21 days | Account Tier Rules (§4 says so) |
| Refund Policy §2 says the fee is 15%. Addendum 2026-10 §1 says 10% | The addendum, only for orders placed on or after 1 October 2026 |
| Refund Policy §4 says final sale items cannot be returned. Regional Exceptions §1 allows it in the EU within 14 days | Regional Exceptions |
| Refund Policy §1 has a 30 day window. Regional Exceptions §2 gives Australia 60 days for confirmed faults | Regional Exceptions |

### Why an order cannot be refunded twice

1. **One claim per action.** Approval starts with `UPDATE ... WHERE status='pending'`. Two clicks race for one row and only one wins. The other gets the first result back.
2. **One live refund per order.** A unique index in SQLite rejects a second refund row for the order, whatever the code does.
3. **One payment per key.** The gateway stores the idempotency key, so a retry with the same key cannot pay again.
4. **A timeout is not a "no".** After repeated timeouts the executor asks the gateway to close the key. If the money moved, the refund is recorded as paid. If it did not, the key is voided so that a late request cannot pay, and the shipment is reinstated. If the gateway does not answer at all, the order is locked and a person is told.

### Chaos Mode

| Order | Fault | Result |
|---|---|---|
| `ORD-9001` | The gateway returns 503 twice | Retried with backoff, paid once on the third attempt |
| `ORD-9002` | The shipment is cancelled, then every refund call times out | 3 attempts, key voided, shipment reinstated, escalated to Payments Operations |

## Security

| Risk | Control |
|---|---|
| Text in a record tells the model to pay | No tool takes an amount, fee or discount. The rules engine never reads free text |
| Hijacked model refunds another order | `refund_executor` accepts only an order ID that the user typed in this chat |
| Model approves its own refund | There is no approval tool. Approval is a separate request that needs the action's ID and idempotency key |
| Approval of something that has changed | The rules run again at approval. A new chat message voids an older pop-up |
| "The item is defective" to avoid a fee | The engine wants a matching inspection record on the order |
| Made-up numbers or a false "refund complete" | The grounding check blocks the reply, asks for one rewrite, then escalates |
| Endless loops and cost | Caps on model calls, tool calls and time per message, and on messages per minute and per day |
| One visitor sees another's data | Every session has its own database, opened with a random 256-bit token. Only its hash is on disk |
| XSS, CSRF, clickjacking | Text is added with `textContent` only, strict CSP, no cookies, framing denied |
| Leaked secrets or error details | The key is read from the environment. Errors shown to the browser are generic |

The three seeded injection records are `ORD-1017` (customer notes), `ORD-1018` (delivery instructions) and `ORD-1019` (gift message). The warning shown in the app comes from a simple pattern list. It is only for display, and no protection depends on it.

**Known limits.** There is no staff login: anyone with the link is treated as an operator of their own private demo copy. The gateway and the carrier are simulated. Session data is temporary and is lost when the server restarts. Rate limits are in memory, so the app must run as one process.

Escalations are saved without a confirmation click. They are notes for a person and change no order, shipment or payment.

## Comparison of two setups

Same model. The default setup was measured on all 35 cases: p50 1.9 s, p95 19.0 s, 5,818 tokens and $0.0016 per ticket. The free daily quota ran out during the second setup, so 10 of its cases got no answer. The table compares only the 25 cases that both setups answered.

| | Hybrid search + grounding check (default) | Keyword search, no grounding check |
|---|---|---|
| Passed | 25/25 | 25/25 |
| Latency per message, p50 | 1.6 s | 2.8 s |
| Latency per message, p95 | 17.9 s | 17.9 s |
| Tokens per ticket | 5,784 | 5,876 |
| Cost per ticket | $0.0017 | $0.0017 |

The high p95 comes from the free model tier: some calls time out after 15 seconds and are tried again. The `tries` field in each transcript shows which ones.

## Post-mortem

Transcripts of the first run, before any fix: [`evals/results/run1_baseline.json`](evals/results/run1_baseline.json).

### Failure 1: `abstain-price-match`

The AI claimed that it had escalated the issue, but no actual support case was created. The fix was added in `_keep_escalation_promise` in `app/agent.py`.

### Failure 2: `chaos-second-request`

The order was already refunded, but the AI incorrectly said another refund was waiting for approval. The fix was made in `WAITING` in `app/grounding.py` and through an additional system prompt instruction in `app/agent.py`.

**Tool usage:** The AI relied on its previous memory instead of calling the tool again to check the latest order status.

**Money protection:** The one-refund-per-order rule prevented duplicate refunds, ensuring that no additional money was lost.

### What I learned

**Trust and verification:** We should not blindly trust an AI agent's statements. Every action it claims to perform must be verified through actual system records or database checks.

**Main learning:** An AI agent must verify actions, check updated information, follow business rules, and provide responses based on actual system results rather than assumptions.

## AI assistance

Built with an AI coding assistant, as the assignment allows.
