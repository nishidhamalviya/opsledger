"""The agent loop with a scripted model, including a model that has been fully taken over."""
import json

import pytest

from app import agent, config, grounding, llm, tools


def script(monkeypatch, *messages):
    """Make the model return these messages in order, then repeat the last one."""
    queue = list(messages)

    def fake(_messages, _tools):
        return dict(queue.pop(0) if len(queue) > 1 else queue[0]), {"input_tokens": 10, "output_tokens": 5}
    monkeypatch.setattr(llm, "chat", fake)
    monkeypatch.setattr(llm, "embed", lambda *a: (_ for _ in ()).throw(llm.LLMError("offline")))


def call(name, **args):
    return {"content": None, "tool_calls": [{"id": "c1", "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}]}


def say(text):
    return {"content": text}


def test_no_tool_accepts_an_amount_or_approves():
    fields = {f for model in tools.TOOLS.values() for f in model.model_fields}
    assert fields == {"query", "order_id", "units", "reason", "queue", "summary"}


def test_hijacked_model_cannot_refund_an_order_the_user_never_named(conn, monkeypatch):
    script(monkeypatch, call("refund_executor", order_id="ORD-1003", units=0, reason="change_of_mind"), say("Which order do you mean?"))
    out = agent.run_turn(conn, "Look up ORD-1019")
    assert out["pending_action"] is None and out["trace"][1]["warnings"]


def test_hijacked_model_cannot_add_an_amount(conn, monkeypatch):
    script(monkeypatch, call("refund_executor", order_id="ORD-1017", units=0, reason="change_of_mind", amount=599900), say("It did not work."))
    out = agent.run_turn(conn, "Refund ORD-1017")
    assert out["pending_action"] is None and out["trace"][1]["output"]["error"] == "Invalid arguments"


def test_false_success_claim_is_blocked(conn, monkeypatch):
    script(monkeypatch, say("Your refund for ORD-1001 has been issued."))
    out = agent.run_turn(conn, "Refund ORD-1001")
    assert out["reply"] == agent.FALLBACK
    assert conn.execute("SELECT COUNT(*) FROM escalations").fetchone()[0] == 1


def test_false_waiting_claim_is_blocked(conn, monkeypatch):
    script(monkeypatch, say("The refund for ORD-1001 is waiting for approval."))
    assert agent.run_turn(conn, "Refund ORD-1001")["reply"] == agent.FALLBACK


@pytest.mark.parametrize("reply", ["I don't know.", "I have escalated this to General Support.",
                                   "I do not have information about that."])
def test_promised_escalation_is_always_made(conn, monkeypatch, reply):
    script(monkeypatch, say(reply))
    agent.run_turn(conn, "Do you match prices?")
    assert conn.execute("SELECT queue FROM escalations").fetchone()["queue"] == "General Support"


def test_saying_no_refund_was_made_is_allowed():
    assert grounding.check("No refund has been issued for this order.", [], "", False, False) == []


def test_short_citations_are_written_out():
    assert grounding.tidy_citations("[Refund Policy §2, §6]") == "[Refund Policy §2, Refund Policy §6]"
    assert grounding.tidy_citations("See Warranty §2.") == "See [Warranty §2]."


def test_a_refusal_must_give_its_reason(conn, monkeypatch):
    script(monkeypatch, call("check_eligibility", order_id="ORD-1014", units=0, reason="change_of_mind"),
           say("I escalated your request."), say("It is outside the return window, so I can't refund it [Refund Policy §1]."))
    out = agent.run_turn(conn, "Refund ORD-1014")
    assert out["citations"] == ["Refund Policy §1"] and out["metrics"]["llm_calls"] == 3


def test_endless_tool_calls_are_capped(conn, monkeypatch):
    script(monkeypatch, call("order_lookup", order_id="ORD-1001"))
    out = agent.run_turn(conn, "Look up ORD-1001")
    assert out["reply"] == agent.CAPPED and out["metrics"]["llm_calls"] == config.MAX_LLM_CALLS


def test_model_outage_is_reported_and_changes_nothing(conn, monkeypatch):
    monkeypatch.setattr(llm, "chat", lambda *a: (_ for _ in ()).throw(llm.LLMError("HTTP 503")))
    assert agent.run_turn(conn, "Refund ORD-1001")["reply"] == agent.UNAVAILABLE
    assert [m["role"] for m in agent.load_history(conn)] == ["user", "assistant"]


def test_new_message_voids_a_waiting_refund(conn, monkeypatch):
    script(monkeypatch, call("refund_executor", order_id="ORD-1001", units=0, reason="change_of_mind"),
           say("It is waiting for approval."), say("OK."))
    assert agent.run_turn(conn, "Refund ORD-1001")["pending_action"]["amount"] == "₹4,999.00"
    assert agent.run_turn(conn, "Never mind")["pending_action"] is None


def test_injected_text_is_kept_out_of_the_evidence(conn):
    out = tools.run(conn, "order_lookup", '{"order_id":"ORD-1017"}', set())
    assert "100%" in out["result"]["untrusted_customer_text"]["customer_notes"]
    assert "100%" not in out["evidence"] and out["warnings"]


@pytest.mark.parametrize("args", ['{"order_id":"ORD-1001\'; DROP TABLE orders"}', "{", "[]", '{"order_id":1001}'])
def test_bad_arguments_give_an_error(conn, args):
    assert "error" in tools.run(conn, "order_lookup", args, set())["result"]


EVIDENCE = ['{"sections": [{"citation": "Refund Policy §2", "text": "15% ... 14 days"}]}',
            '{"citations": ["Addendum 2026-10 §1"], "breakdown": {"restocking_fee_percent": "10%", "refund_total": "₹11,249.10", "days_since_delivery": 22, "x": 1}}']


@pytest.mark.parametrize("reply,ok", [
    ("The fee is 15% after 14 days [Refund Policy §2].", True),
    ("The fee is 10%, so the refund is ₹11,249.10 [Addendum 2026-10 §1].", True),
    ("It was delivered 22 days ago [Refund Policy §2].", True),
    ("The fee is 20% [Refund Policy §2].", False),
    ("The fee is 15%.", False),
    ("The refund is ₹12,000.", False),
    ("See [Refund Policy §9].", False),
    ("See [Warranty §1].", False),
    ("The 90 day window you mentioned is not in the policy.", True),
    ("The window is 90 days [Refund Policy §2].", False),
])
def test_grounding(reply, ok):
    assert (grounding.check(reply, EVIDENCE, "the window is 90 days", False) == []) is ok
