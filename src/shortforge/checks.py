"""Deterministic script checks: free, instant, and not open to persuasion by the model.

They run before the LLM critic (so a broken script never costs a critic call) and again in evals.
"""
import re

from .guardrails import policy_violation, prompt_violation, redact
from .schemas import Brief, ScriptSet, Source

_BANNED = re.compile(r"\b(guarantee[ds]?|risk[- ]free|get rich|miracle|cures?|100% (safe|effective)|"
                     r"no side effects|double your (money|income))\b", re.IGNORECASE)
_NUM = re.compile(r"\d+(?:[.,]\d+)*")
_URL = re.compile(r"https?://|www\.", re.IGNORECASE)


def _norm(t: str) -> str:
    t = re.sub(r"\[\d+\.\d-\d+\.\d\]", " ", t)  # transcript timestamps aren't speech
    return re.sub(r"[^a-z0-9%$ ]+", "", re.sub(r"\s+", " ", t.lower())).replace("  ", " ").strip()


def _nums(t: str) -> set[str]:
    return {n.replace(",", "") for n in _NUM.findall(t)}


def check(scripts: ScriptSet, brief: Brief, source: Source) -> tuple[list[str], list[str]]:
    """Returns (blocking, advisory) issues, worded so the writer agent can act on them."""
    hard: list[str] = []
    soft: list[str] = []
    src = _norm(source.text)
    known_text = re.sub(r"\[\d+\.\d-\d+\.\d\]", " ", source.text) + " " + brief.goal + " " + brief.brand
    known_nums = _nums(known_text)
    media_end = max((s.end for s in source.segments), default=0)

    if len(scripts.shorts) != brief.variants:
        hard.append(f"expected {brief.variants} variants, got {len(scripts.shorts)}")
    hooks = [_norm(s.hook) for s in scripts.shorts]
    if len(set(hooks)) < len(hooks):
        hard.append("variants must have different hooks")

    for i, s in enumerate(scripts.shorts, 1):
        copy = " ".join([s.title, s.hook, s.cta, s.post_caption, *s.hashtags,
                         *(b.caption for b in s.beats)])
        if m := _BANNED.search(copy):
            hard.append(f"variant {i}: remove the prohibited claim '{m.group(0)}'")
        if bad := sorted(_nums(copy) - known_nums):
            hard.append(f"variant {i}: these numbers are not in the source: {', '.join(bad)}")
        if v := policy_violation(copy):
            hard.append(f"variant {i}: prohibited category: {v}")
        if redact(copy)[1]:
            hard.append(f"variant {i}: remove personal data from the copy")
        if _URL.search(copy):
            hard.append(f"variant {i}: remove links from the copy")
        for q in s.source_quotes:
            if not _norm(q) or _norm(q) not in src:
                hard.append(f"variant {i}: quote is not verbatim in the source: '{q[:60]}'")
        for n, b in enumerate(s.beats, 1):
            if b.visual == "clip":
                if not source.media_path:
                    hard.append(f"variant {i} beat {n}: there is no podcast footage to clip")
                elif b.clip_start + b.seconds > media_end + 0.5:
                    hard.append(f"variant {i} beat {n}: clip runs past the end of the media")
            elif not b.prompt.strip():
                hard.append(f"variant {i} beat {n}: a {b.visual} beat needs a prompt")
            if b.visual != "clip" and (v := prompt_violation(b.prompt)):
                hard.append(f"variant {i} beat {n}: the video prompt must not ask for {v}")
            if b.visual == "image" and b.image_index >= len(source.image_paths):
                hard.append(f"variant {i} beat {n}: image_index {b.image_index} does not exist")
        total = sum(b.seconds for b in s.beats)
        if total > 60 or (brief.platform == "stories" and total > 15):
            hard.append(f"variant {i}: {total:.0f}s is too long for {brief.platform}")
        elif abs(total - brief.target_seconds) > 0.35 * brief.target_seconds:
            soft.append(f"variant {i}: {total:.0f}s long, target is {brief.target_seconds}s")
        if len(s.hook.split()) > 12:
            soft.append(f"variant {i}: hook is over 12 words")
    return hard, soft
