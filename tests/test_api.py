import pytest
from fastapi.testclient import TestClient

from app import agent, config, executor, main, sessions


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    for name in ("chats_per_ip", "sessions_per_ip", "actions_per_ip", "chats_per_day"):
        old = getattr(main, name)
        monkeypatch.setattr(main, name, sessions.RateLimiter(old.limit, old.window))
    return TestClient(main.app, raise_server_exceptions=False)


def login(client):
    return {"X-Session-Token": client.post("/api/session", json={}).json()["token"]}


def stage(headers, order="ORD-1001"):
    with sessions.open_session(headers["X-Session-Token"]) as conn:
        executor.stage(conn, order, None, "change_of_mind")
        return agent.pending_action(conn)


def test_approve_flow_and_table(client):
    me = login(client)
    action = stage(me)
    url, body = f"/api/actions/{action['id']}/approve", {"idempotency_key": action["idempotency_key"]}
    assert client.post(url, json={"idempotency_key": "wrong"}, headers=me).status_code == 409
    assert client.post(url, json=body, headers=me).json()["status"] == "succeeded"
    assert client.post(url, json=body, headers=me).json()["replayed"] is True
    refunds = client.get("/api/state", headers=me).json()["refunds"]
    assert [r["amount"] for r in refunds if r["order_id"] == "ORD-1001"] == ["₹4,999.00"]


def test_sessions_are_separate(client):
    me, other = login(client), login(client)
    action = stage(me)
    r = client.post(f"/api/actions/{action['id']}/approve", json={"idempotency_key": action["idempotency_key"]}, headers=other)
    assert r.status_code == 404


@pytest.mark.parametrize("token", ["", "x", "../../etc/passwd", "a" * 43, "a" * 5000])
def test_bad_tokens(client, token):
    assert client.get("/api/state", headers={"X-Session-Token": token}).status_code in (401, 422)


def test_limits_and_headers(client, monkeypatch):
    me = login(client)
    monkeypatch.setattr(agent, "run_turn", lambda conn, text: {"reply": text})
    assert client.post("/api/chat", json={"message": "x" * 2001}, headers=me).status_code == 422
    assert client.post("/api/chat", json={"message": "x" * 20000}, headers=me).status_code == 413
    assert client.post("/api/chat", json={"message": "hi", "role": "system"}, headers=me).status_code == 422
    codes = [client.post("/api/chat", json={"message": "hi"}, headers=me).status_code for _ in range(13)]
    assert codes == [200] * 12 + [429]
    page = client.get("/")
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert "unsafe" not in page.headers["content-security-policy"]


def test_errors_do_not_leak_details(client, monkeypatch):
    me = login(client)

    def boom(conn, text):
        raise RuntimeError("secret-detail")
    monkeypatch.setattr(agent, "run_turn", boom)
    r = client.post("/api/chat", json={"message": "hi"}, headers=me)
    assert r.status_code == 500 and "secret-detail" not in r.text
