"""Anonymous sessions and request limits.

The browser holds a random token and sends it in a header. There are no cookies, so another
website cannot make the browser act for the user (no CSRF). Only a hash of the token is used on
disk, so a file name does not give access to a session.
"""
import hashlib
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from pathlib import Path

from . import config, db, executor
from .seed import seed

TOKEN = re.compile(r"^[A-Za-z0-9_-]{43}$")
_chat_locks: dict[str, threading.Lock] = defaultdict(threading.Lock)


def _path(token: str) -> Path:
    return config.DATA_DIR / f"{hashlib.sha256(token.encode()).hexdigest()}.db"


def _clean_up() -> None:
    """Delete expired sessions, then the oldest ones above the cap."""
    files = sorted(config.DATA_DIR.glob("*.db"), key=lambda p: p.stat().st_mtime)
    extra = len(files) - config.MAX_SESSIONS + 1
    for i, path in enumerate(files):
        if i < extra or time.time() - path.stat().st_mtime > config.SESSION_TTL_S:
            path.unlink(missing_ok=True)
            _chat_locks.pop(path.stem, None)


def create() -> str:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    _clean_up()
    token = secrets.token_urlsafe(32)
    conn = db.connect(_path(token))
    try:
        seed(conn)
    finally:
        conn.close()
    return token


@contextmanager
def open_session(token: str):
    """Yields the database for this token, or None if the session does not exist."""
    if not TOKEN.match(token or "") or not _path(token).exists():
        yield None
        return
    conn: sqlite3.Connection = db.connect(_path(token))
    try:
        executor.recover_stuck(conn)
        yield conn
    finally:
        conn.close()


def chat_lock(token: str) -> threading.Lock:
    return _chat_locks[_path(token).stem]


class RateLimiter:
    """Sliding window, kept in memory. Enough for one server process."""

    def __init__(self, limit: int, window_s: int):
        self.limit, self.window = limit, window_s
        self.hits: dict[str, deque] = {}
        self.lock = threading.Lock()

    def allow(self, key: str) -> bool:
        cutoff = time.monotonic() - self.window
        with self.lock:
            if len(self.hits) > 5000:  # forget idle callers so memory stays bounded
                self.hits = {k: q for k, q in self.hits.items() if q and q[-1] > cutoff}
            queue = self.hits.setdefault(key, deque())
            while queue and queue[0] <= cutoff:
                queue.popleft()
            if len(queue) >= self.limit:
                return False
            queue.append(time.monotonic())
            return True
