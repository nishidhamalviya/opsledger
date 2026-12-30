"""A small client for any OpenAI-compatible API (Gemini by default)."""
import random
import time

import httpx

from . import config


class LLMError(Exception):
    pass


_http = httpx.Client(timeout=httpx.Timeout(15, connect=5))


def _post(path: str, payload: dict, attempts: int = 3) -> tuple[dict, int]:
    """Returns the response and how many tries it took."""
    if not config.LLM_API_KEY:
        raise LLMError("LLM_API_KEY is not set")
    last = "no attempt was made"
    for attempt in range(attempts):
        try:
            response = _http.post(f"{config.LLM_BASE_URL}{path}", json=payload,
                                  headers={"Authorization": f"Bearer {config.LLM_API_KEY}"})
            if response.status_code == 200:
                return response.json(), attempt + 1
            last = f"HTTP {response.status_code}"
            if response.status_code not in (408, 429, 500, 502, 503, 504):
                break
        except httpx.HTTPError as exc:
            last = type(exc).__name__
        if attempt < attempts - 1:
            time.sleep(1.5 * 2 ** attempt + random.uniform(0, 0.5))
    raise LLMError(last)


def chat(messages: list[dict], tools: list[dict]) -> tuple[dict, dict]:
    """Returns the raw assistant message and the token usage."""
    payload = {"model": config.LLM_MODEL, "messages": messages, "temperature": 0}
    if tools:
        payload["tools"] = tools
    try:
        # With a fallback configured, switch quickly instead of waiting out a rate limit.
        data, tries = _post("/chat/completions", payload, 1 if config.LLM_FALLBACK_MODEL else 3)
    except LLMError:
        if not config.LLM_FALLBACK_MODEL:
            raise
        payload["model"] = config.LLM_FALLBACK_MODEL
        data, tries = _post("/chat/completions", payload)
        tries += 1
    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError):
        raise LLMError("the response had no message") from None
    usage = data.get("usage") or {}
    prompt = usage.get("prompt_tokens", 0)
    # Thinking tokens are billed as output but only show up in the total.
    output = max(usage.get("completion_tokens", 0), usage.get("total_tokens", 0) - prompt)
    return message, {"input_tokens": prompt, "output_tokens": output, "tries": tries, "model": payload["model"]}


def embed(texts: list[str], attempts: int = 2) -> list[list[float]]:
    data, _ = _post("/embeddings", {"model": config.EMBED_MODEL, "input": texts, "dimensions": 256}, attempts)
    return [row["embedding"] for row in sorted(data["data"], key=lambda r: r.get("index", 0))]
