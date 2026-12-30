"""All settings, read from environment variables. No secret has a default value."""
import os
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv() -> None:
    """Read KEY=VALUE lines from .env for local use. Real environment variables win."""
    path = ROOT / ".env"
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


_load_dotenv()

LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://generativelanguage.googleapis.com/v1beta/openai").rstrip("/")
LLM_MODEL = os.getenv("LLM_MODEL", "gemini-3.1-flash-lite")
# Tried when the main model is rate limited. Free tiers count each model separately.
LLM_FALLBACK_MODEL = os.getenv("LLM_FALLBACK_MODEL", "")
EMBED_MODEL = os.getenv("EMBED_MODEL", "gemini-embedding-001")

# USD per one million tokens, used for the cost figures. Update when the model changes.
PRICE_IN = float(os.getenv("PRICE_IN_PER_M", "0.25"))
PRICE_OUT = float(os.getenv("PRICE_OUT_PER_M", "1.50"))

# The demo runs on a fixed business date, so date windows give the same answer every day.
TODAY = date.fromisoformat(os.getenv("BUSINESS_DATE", "2026-12-30"))

DATA_DIR = Path(os.getenv("DATA_DIR", str(ROOT / "data")))

# Switches used by the ablation study.
RETRIEVAL_MODE = os.getenv("RETRIEVAL_MODE", "hybrid")  # hybrid | keyword
GROUNDING = os.getenv("GROUNDING", "on") == "on"

# Hard limits.
MAX_LLM_CALLS = 6  # per user message, including one grounding rewrite
MAX_TOOL_CALLS = 8  # per user message
TURN_DEADLINE_S = 60
MAX_MESSAGE_CHARS = 2000
MAX_TURNS_PER_SESSION = 40
MAX_BODY_BYTES = 16_384
MAX_SESSIONS = 200
SESSION_TTL_S = 6 * 3600
CHATS_PER_IP_PER_MINUTE = int(os.getenv("CHATS_PER_IP_PER_MINUTE", "12"))
SESSIONS_PER_IP_PER_HOUR = int(os.getenv("SESSIONS_PER_IP_PER_HOUR", "30"))
CHATS_PER_DAY = int(os.getenv("CHATS_PER_DAY", "250"))  # whole app: caps the API bill
# Header holding the real client IP. Set it only when your host overwrites that header.
CLIENT_IP_HEADER = os.getenv("CLIENT_IP_HEADER", "")
