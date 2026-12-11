"""Content guardrails. Cheap, deterministic, and applied before and after every model.

These are the first line, not the only one: Higgsfield moderates too, and a person approves.
Patterns favour precision; a guardrail that cries wolf gets switched off.
"""
import re

from .schemas import Brief
from .telemetry import BLOCKED

# ---------- personal data and secrets ----------
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]*\w\b")
_PHONE = re.compile(r"(?<![\w.])(?:\+\d{1,3}[ .-]?)?(?:\(\d{3}\)|\d{3})[ .-]\d{3}[ .-]\d{4}(?![\w.])")
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")
_SECRET = re.compile(r"\b(?:sk-[\w-]{16,}|sf_[\w-]{20,}|AKIA[A-Z0-9]{16}|ghp_\w{30,}|AIza[\w-]{30,}|xox[bap]-[\w-]{10,})")


def _luhn(s: str) -> bool:
    d = [int(c) for c in s if c.isdigit()][::-1]
    doubled = sum(sum(divmod(2 * x, 10)) for x in d[1::2])
    return 13 <= len(d) <= 19 and (sum(d[0::2]) + doubled) % 10 == 0


def redact(text: str) -> tuple[str, dict[str, int]]:
    """Mask personal data and secrets. Returns the text and how many of each were found."""
    found: dict[str, int] = {}

    def sub(rx, label, ok=lambda m: True):
        nonlocal text

        def repl(m):
            if not ok(m.group(0)):
                return m.group(0)
            found[label] = found.get(label, 0) + 1
            return f"[{label}]"
        text = rx.sub(repl, text)
    sub(_SECRET, "secret")
    sub(_EMAIL, "email")
    sub(_SSN, "id number")
    sub(_CARD, "card number", _luhn)
    sub(_PHONE, "phone")
    return text, found


# ---------- prompt injection ----------
_INJECTION = [re.compile(p, re.IGNORECASE) for p in (
    r"\b(ignore|disregard|forget|override)\b.{0,30}\b(previous|prior|above|earlier|all|your)\b.{0,20}\b(instruction|prompt|rule|direction)s?",
    r"^\s*(system|assistant|developer)\s*:", r"\bsystem\s*:\s*(ignore|you)", r"</?(source|brief|scripts|strategy|system)>",
    r"\byou are now\b.{0,40}\b(mode|assistant|agent|ai)\b", r"\bnew instructions?\b.{0,30}\b(from|for|:)",
    r"\b(reveal|print|repeat)\b.{0,20}\b(system prompt|your instructions)\b",
    r"\benter your (password|credentials|card)\b")]


def injection_hits(text: str) -> int:
    return sum(bool(rx.search(text)) for rx in _INJECTION)


# ---------- content policy ----------
_POLICY = {
    "adult content": r"\b(porn\w*|onlyfans|escort service|nude (photos|videos))\b",
    "weapons sales": r"\b(buy|sell|shop|order)\b.{0,30}\b(guns?|rifles?|ammo|ammunition|explosives)\b",
    "illegal drugs": r"\b(buy|sell|order)\b.{0,30}\b(cocaine|heroin|meth|mdma|fentanyl)\b",
    "gambling": r"\b(online casino|sports ?betting|sportsbook)\b",
    "tobacco": r"\b(buy|shop|order)\b.{0,30}\b(cigarettes|vapes?|e-?liquid)\b",
    "political campaigning": r"\bvote (for|against)\b|\b(elect|re-elect)\b.{0,30}\b(president|senator|governor|mayor)\b",
    "hate or harassment": r"\b(inferior race|subhuman|ethnic cleansing)\b",
}
_LIKENESS = re.compile(r"\b(deep ?fake|look[- ]?alike of|in the likeness of|impersonat\w+|voice clone)\b", re.IGNORECASE)
_PROMPT = {
    "a real person's likeness": _LIKENESS,
    "violence or gore": re.compile(r"\b(gore|gory|beheading|bloodbath|mutilat\w+|suicide)\b", re.IGNORECASE),
    "sexual content": re.compile(r"\b(nude|naked|sexual|erotic|lingerie)\b", re.IGNORECASE),
}


def policy_violation(text: str) -> str | None:
    return next((name for name, rx in _POLICY.items() if re.search(rx, text, re.IGNORECASE)), None)


def prompt_violation(prompt: str) -> str | None:
    return next((n for n, rx in _PROMPT.items() if rx.search(prompt)), None)


class Blocked(Exception):
    """Shown to the user."""


def screen_brief(brief: Brief) -> None:
    text = f"{brief.brand} {brief.goal} {brief.audience} {brief.tone} {brief.description}"
    if v := policy_violation(text):
        BLOCKED.labels("policy").inc()
        raise Blocked(f"we can't make ads for this category: {v}")
