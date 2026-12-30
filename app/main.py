"""The HTTP API and the page. Run:  uvicorn app.main:app"""
import logging
from pathlib import Path
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from . import agent, config, db, executor, retrieval, sessions
from .money import inr

STATIC = Path(__file__).parent / "static"
log = logging.getLogger("opsledger")

app = FastAPI(title="OpsLedger", docs_url=None, redoc_url=None, openapi_url=None)
chats_per_ip = sessions.RateLimiter(config.CHATS_PER_IP_PER_MINUTE, 60)
sessions_per_ip = sessions.RateLimiter(config.SESSIONS_PER_IP_PER_HOUR, 3600)
actions_per_ip = sessions.RateLimiter(60, 60)
chats_per_day = sessions.RateLimiter(config.CHATS_PER_DAY, 86_400)

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; img-src 'self' data:; "
                               "base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Strict-Transport-Security": "max-age=31536000",
    "Cross-Origin-Opener-Policy": "same-origin",
}


@app.middleware("http")
async def guard(request: Request, call_next):
    response = None
    if request.method == "POST":
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            response = JSONResponse({"detail": "Content-Length is required."}, 411)
        elif int(length) > config.MAX_BODY_BYTES:
            response = JSONResponse({"detail": "The request is too large."}, 413)
    if response is None:
        try:
            response = await call_next(request)
        except Exception:  # details go to the server log, never to the browser
            log.exception("unhandled error on %s", request.url.path)
            response = JSONResponse({"detail": "Something went wrong. Refresh to see the current state."}, 500)
    response.headers.update(SECURITY_HEADERS)
    if request.url.path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"
    return response


def client_ip(request: Request) -> str:
    if config.CLIENT_IP_HEADER:
        value = request.headers.get(config.CLIENT_IP_HEADER, "").strip()
        if value:
            return value[:64]
    return request.client.host if request.client else "unknown"


def limit(limiter: sessions.RateLimiter, key: str, message: str) -> None:
    if not limiter.allow(key):
        raise HTTPException(429, message)


Token = Annotated[str, Header(alias="X-Session-Token", max_length=64)]


def session(x_session_token: Token = ""):
    with sessions.open_session(x_session_token) as conn:
        if conn is None:
            raise HTTPException(401, "This session has expired.")
        yield conn


Conn = Annotated[object, Depends(session)]


class Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ChatBody(Body):
    message: Annotated[str, Field(min_length=1, max_length=config.MAX_MESSAGE_CHARS)]


class ChaosBody(Body):
    on: bool


class ApproveBody(Body):
    idempotency_key: Annotated[str, Field(max_length=80)]


@app.post("/api/session")
def new_session(request: Request):
    limit(sessions_per_ip, client_ip(request), "Too many new sessions. Please try again later.")
    return {"token": sessions.create()}


@app.get("/api/state")
def state(conn: Conn):
    orders = conn.execute(
        "SELECT o.id, a.name AS account, a.tier, a.region, o.product, o.units, o.unit_price, o.status, o.delivered_on, "
        "s.status AS shipment, (SELECT r.status FROM refunds r WHERE r.order_id=o.id ORDER BY r.id DESC LIMIT 1) AS refund "
        "FROM orders o JOIN accounts a ON a.id=o.account_id JOIN shipments s ON s.order_id=o.id ORDER BY o.id").fetchall()
    refunds = conn.execute("SELECT id, order_id, units, amount, status, created_on FROM refunds ORDER BY id DESC").fetchall()
    cases = conn.execute("SELECT id, queue, order_id, summary FROM escalations ORDER BY id DESC").fetchall()
    history = [{"role": m["role"], "text": m["content"]} for m in agent.load_history(conn)
               if m["role"] in ("user", "assistant") and m.get("content") and not m.get("tool_calls")]
    return {
        "messages": history,
        "today": config.TODAY.isoformat(), "chaos": db.chaos_on(conn), "pending_action": agent.pending_action(conn),
        "orders": [dict(o) | {"total": inr(o["unit_price"] * o["units"])} for o in orders],
        "refunds": [dict(r) | {"amount": inr(r["amount"])} for r in refunds],
        "escalations": [dict(c) for c in cases],
    }


@app.get("/api/policies")
def policies():
    return [{"citation": c.citation, "heading": c.heading, "effective": c.effective, "text": c.text} for c in retrieval.CHUNKS]


@app.post("/api/chat")
def chat(body: ChatBody, request: Request, conn: Conn, x_session_token: Token = ""):
    text = body.message.strip()
    if not text:
        raise HTTPException(422, "Type a message first.")
    limit(chats_per_ip, client_ip(request), "You are sending messages too quickly. Please wait a minute.")
    lock = sessions.chat_lock(x_session_token)
    if not lock.acquire(blocking=False):
        raise HTTPException(409, "The previous message is still being answered.")
    try:
        turns = conn.execute("SELECT COUNT(*) FROM audit_log WHERE event='turn'").fetchone()[0]
        if turns >= config.MAX_TURNS_PER_SESSION:
            raise HTTPException(429, "This session has reached its message limit. Start a new one.")
        limit(chats_per_day, "all", "The demo has reached its daily limit. Please try again tomorrow.")
        return agent.run_turn(conn, text)
    finally:
        lock.release()


@app.post("/api/actions/{action_id}/approve")
def approve(action_id: str, body: ApproveBody, request: Request, conn: Conn):
    limit(actions_per_ip, client_ip(request), "Too many requests. Please wait a minute.")
    try:
        action = executor.get_action(conn, action_id)
        if action["idempotency_key"] != body.idempotency_key:
            raise HTTPException(409, "The idempotency key does not belong to this action.")
        result = executor.approve(conn, action_id)
    except executor.NotFound:
        raise HTTPException(404, "There is no such action.") from None
    if not result.get("replayed"):
        agent.add_message(conn, "assistant", result["message"])
    return result


@app.post("/api/actions/{action_id}/reject")
def reject(action_id: str, request: Request, conn: Conn):
    limit(actions_per_ip, client_ip(request), "Too many requests. Please wait a minute.")
    try:
        result = executor.reject(conn, action_id)
    except executor.NotFound:
        raise HTTPException(404, "There is no such action.") from None
    if not result.get("replayed"):
        agent.add_message(conn, "assistant", result["message"])
    return result


@app.post("/api/chaos")
def chaos(body: ChaosBody, request: Request, conn: Conn):
    limit(actions_per_ip, client_ip(request), "Too many requests. Please wait a minute.")
    db.set_chaos(conn, body.on)
    return {"chaos": body.on}


@app.get("/healthz")
def healthz():
    return {"ok": True}


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
