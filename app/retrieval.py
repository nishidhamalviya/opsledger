"""Policy search: BM25 keywords plus embedding similarity, joined with reciprocal rank fusion.

One chunk is one numbered section, so a citation always points at exactly one place.
Section vectors are stored in policies/vectors.json. Rebuild them after editing a policy:
    python -m app.retrieval
"""
import hashlib
import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from . import config, llm

POLICY_DIR = Path(__file__).parent / "policies"
VECTOR_FILE = POLICY_DIR / "vectors.json"
TOP_K = 5
RRF_K = 60
STOPWORDS = set("a an and any are as at be by can do does for from has have how i if in is it its me my no not of on or "
                "our so that the their then there this to us was we what when which who will with you your".split())


@dataclass(frozen=True)
class Chunk:
    citation: str  # "Refund Policy §2"
    heading: str
    effective: str
    text: str

    @property
    def full(self) -> str:
        return f"{self.citation} {self.heading}\n{self.text}"


def load_chunks() -> list[Chunk]:
    chunks = []
    for path in sorted(POLICY_DIR.glob("*.md")):
        body = path.read_text(encoding="utf-8")
        title = re.search(r"^# (.+)$", body, re.M).group(1)
        effective = re.search(r"^Effective: (.+)$", body, re.M).group(1)
        for number, heading, text in re.findall(r"^## (\d+)\. (.+)\n((?:(?!## ).*\n?)*)", body, re.M):
            chunks.append(Chunk(f"{title} §{number}", heading, effective, text.strip()))
    return chunks


def tokens(text: str) -> list[str]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return [w[:-1] if len(w) > 3 and w.endswith("s") else w for w in words if w not in STOPWORDS]


CHUNKS = load_chunks()
BY_CITATION = {c.citation: c for c in CHUNKS}
_DOCS = [Counter(tokens(c.full)) for c in CHUNKS]
_AVG_LEN = sum(sum(d.values()) for d in _DOCS) / len(_DOCS)
_DF = Counter(word for d in _DOCS for word in d)


def _fingerprint() -> str:
    return hashlib.sha256((config.EMBED_MODEL + "".join(c.full for c in CHUNKS)).encode()).hexdigest()


def _load_vectors() -> list[list[float]] | None:
    """Vectors made from an older version of the policies are ignored."""
    if VECTOR_FILE.exists():
        stored = json.loads(VECTOR_FILE.read_text())
        if stored["fingerprint"] == _fingerprint():
            return stored["vectors"]
    return None


_VECTORS = _load_vectors()


def _bm25(query: str) -> list[float]:
    k1, b, n = 1.5, 0.75, len(CHUNKS)
    scores = []
    for doc in _DOCS:
        length = sum(doc.values())
        score = 0.0
        for word in set(tokens(query)):
            if word in doc:
                idf = math.log(1 + (n - _DF[word] + 0.5) / (_DF[word] + 0.5))
                score += idf * doc[word] * (k1 + 1) / (doc[word] + k1 * (1 - b + b * length / _AVG_LEN))
        scores.append(score)
    return scores


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    return dot / (math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b)))


def search(query: str, mode: str | None = None) -> dict:
    """Returns the best sections with every score, so the trace can show why each one was picked."""
    mode = mode or config.RETRIEVAL_MODE
    keyword = _bm25(query)
    vector = None
    if mode == "hybrid":
        if _VECTORS is None:
            mode = "keyword (no vector index)"
        else:
            try:
                q = llm.embed([query])[0]
                vector = [_cosine(q, v) for v in _VECTORS]
            except llm.LLMError:
                mode = "keyword (embedding call failed)"

    fused: Counter = Counter()
    for scores in filter(None, (keyword, vector)):
        ranked = sorted((i for i in range(len(CHUNKS)) if scores[i] > 0), key=lambda i: -scores[i])
        for rank, i in enumerate(ranked[:15], start=1):
            fused[i] += 1 / (RRF_K + rank)

    results = [{"citation": CHUNKS[i].citation, "heading": CHUNKS[i].heading, "effective": CHUNKS[i].effective,
                "text": CHUNKS[i].text,
                "scores": {"fused": round(score, 4), "bm25": round(keyword[i], 2),
                           "vector": round(vector[i], 3) if vector else None}}
               for i, score in fused.most_common(TOP_K)]
    return {"mode": mode, "results": results}


if __name__ == "__main__":
    VECTOR_FILE.write_text(json.dumps({
        "fingerprint": _fingerprint(),
        "vectors": [[round(x, 6) for x in v] for v in llm.embed([c.full for c in CHUNKS])]}))
    print(f"Wrote {len(CHUNKS)} vectors to {VECTOR_FILE}")
