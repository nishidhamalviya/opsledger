"""Checks a finished reply against the evidence before the user sees it.

Blocked: a citation that was never retrieved, a rupee amount, percentage or day count that is not
in the evidence, a policy number with no citation, and a claim about a refund that the database does
not confirm ("it is done", "it is waiting for approval").
"""
import re

from .retrieval import BY_CITATION

TITLES = "|".join(sorted({re.escape(c.split(" §")[0]) for c in BY_CITATION}))
CITATION = re.compile(r"\[([^\[\]]+? §\d+)\]")
MONEY = re.compile(r"(?:₹|Rs\.?|INR)\s*([\d,]+(?:\.\d+)?)", re.I)
PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent)", re.I)
DAYS = re.compile(r"(\d+)[\s-]*(?:(?:to|-|–)\s*(\d+)\s*)?(?:business |calendar )?(?:day|hour|month)s?\b", re.I)
NEGATION = re.compile(r"\b(no|not|never|cannot|can't|isn't|doesn't|don't|won't|unable)\b", re.I)
WAITING = re.compile(r"\b(?:waiting|awaiting|pending|ready)\b[^.\n]{0,40}\bapproval\b|\bprepared\b[^.\n]{0,30}\brefund\b|"
                     r"\brefund\b[^.\n]{0,40}\bprepared\b", re.I)
ESCALATED = re.compile(r"\bescalat(?:ed|ing)\b|\b(?:don['’]t|do not) (?:know|have (?:any |that |this |the |enough )?information)\b", re.I)
DONE = re.compile(r"\b(?:has|have) been (?:successfully )?(?:refunded|issued|paid|executed)\b|\bi(?:'ve| have) "
                  r"(?:refunded|issued|executed)\b|\brefund (?:is|was) (?:complete|successful|issued)", re.I)


def tidy_citations(text: str) -> str:
    """Write short forms out in full: "[Refund Policy §2, §6]" -> "[Refund Policy §2, Refund Policy §6]"."""
    def expand(match: re.Match) -> str:
        title, parts = "", []
        for part in re.split(r"[,;]| and ", match.group(1)):
            name, _, number = part.strip().partition("§")
            title = name.strip() or title
            parts.append(f"{title} §{number}".strip())
        return f"[{', '.join(parts)}]"
    text = re.sub(r"\[([^\[\]]*§[^\[\]]*)\]", expand, text)
    # Bracket a bare "Refund Policy §2" too, so that it is checked and linked like the others.
    return re.sub(rf"\[[^\[\]]*\]|(?:{TITLES}) §\d+", lambda m: m[0] if m[0][0] == "[" else f"[{m[0]}]", text)


def citations_in(text: str) -> list[str]:
    # Accept "[A §1, B §2]" as two citations.
    found = []
    for group in re.findall(r"\[([^\[\]]*§[^\[\]]*)\]", text):
        found += [part.strip() for part in re.split(r"[,;]", group) if part.strip()]
    return list(dict.fromkeys(found))


def _money(text: str) -> set[float]:
    return {float(m.replace(",", "")) for m in MONEY.findall(text) if m.strip(",")}


def _percents(text: str) -> set[float]:
    return {float(p) for p in PERCENT.findall(text)}


def _days(text: str) -> set[int]:
    return {int(n) for pair in DAYS.findall(text) for n in pair if n}


def check(reply: str, evidence: list[str], user_text: str, refund_done: bool,
          refund_waiting: bool = True) -> list[str]:
    """Returns a list of problems. An empty list means the reply is grounded."""
    problems = []
    known = "\n".join(evidence)
    integers = {int(n) for n in re.findall(r"(?<![\d,.-])\d+(?![\d-])", known)}

    for cite in citations_in(reply):
        if cite not in BY_CITATION:
            problems.append(f"[{cite}] is not a real section.")
        elif cite not in known:
            problems.append(f"[{cite}] was cited but not retrieved in this conversation.")

    for line in filter(str.strip, reply.splitlines()):
        cited = citations_in(line)
        cited_text = "\n".join(BY_CITATION[c].text for c in cited if c in BY_CITATION)
        # The user's own numbers may be repeated only to turn them down.
        allowed = user_text if NEGATION.search(line) else ""
        plain = CITATION.sub("", line)

        for amount in _money(plain) - _money(known) - _money(allowed):
            problems.append(f"The amount ₹{amount:,.2f} is not in the evidence.")
        percents, days = _percents(plain), _days(plain)
        for p in percents - _percents(known) - _percents(allowed):
            problems.append(f"{p:g}% is not in the evidence.")
        for d in days - _days(known) - integers - _days(allowed):
            problems.append(f"The period '{d}' is not in the evidence.")
        if (percents | days) and not cited and not NEGATION.search(line):
            problems.append(f"This line has a policy number but no citation: {line.strip()[:80]}")
        if cited_text and (percents - _percents(cited_text) - _percents(_tool_part(evidence)) - _percents(allowed)):
            problems.append(f"A percentage does not match the cited section: {line.strip()[:80]}")

    for sentence in filter(None, re.split(r"(?<=[.!?])\s+|\n", reply)):
        if NEGATION.search(sentence):
            continue  # "no refund is issued" is not a claim that one was made
        if DONE.search(sentence) and not refund_done:
            problems.append("The reply says a refund was made, but no refund has succeeded.")
        if WAITING.search(sentence) and not refund_waiting:
            problems.append("The reply says a refund is prepared or waiting for approval, but none is. "
                            "Call refund_executor for the request in the latest message.")
    return problems


def _tool_part(evidence: list[str]) -> str:
    """Evidence from the rules engine and order records, without the retrieved policy text."""
    return "\n".join(e for e in evidence if '"sections"' not in e)
