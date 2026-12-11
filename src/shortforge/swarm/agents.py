"""The swarm's ADK agents. Each is small, has one job, and has no tools."""
from google.adk import Context, Runner, Workflow
from google.adk.agents.run_config import RunConfig
from google.adk.apps import App
from google.adk.sessions import InMemorySessionService
from google.adk.workflow import JoinNode
from google.genai import types
from pydantic import BaseModel

from ..agents.governance import Governance
from ..agents.models import get_model
from ..agents.workflow import _agent, _skill, material, packed
from ..checks import _norm, check
from ..config import settings
from ..coordination import slot
from ..db import Job
from ..schemas import Angle, Brief, Critique, Findings, ScriptSet, Short, Source
from .layers import LENSES, PATTERNS

PANEL = {
    "audience_reviewer": "You are a member of the target audience, scrolling on a phone, impatient.",
    "brand_reviewer": "You are the brand's founder, protective of its reputation.",
    "fact_reviewer": "You are a fact-checker. Unsupported claims are your main concern.",
}


class SwarmUnsafe(Exception):
    """A draft still broke the rules after its rewrite."""


async def _run(job: Job | None, layer: str, edges: list, message: str, last: str):
    """One ADK run. The slot caps AI calls across the whole cluster, protecting our provider quota."""
    svc = InMemorySessionService()
    runner = Runner(app=App(name="swarm", root_agent=Workflow(name=layer, edges=edges),
                            plugins=[Governance(job, flow=f"swarm.{layer}")]), session_service=svc)
    await svc.create_session(app_name="swarm", user_id="swarm", session_id="s")
    out = None
    async with slot("llm", settings().llm_concurrency, poll=0.1):
        async for e in runner.run_async(
                user_id="swarm", session_id="s", run_config=RunConfig(max_llm_calls=8),
                new_message=types.Content(role="user", parts=[types.Part(text=message)])):
            if e.output is not None and e.node_info and f"/{last}@" in e.node_info.path:
                out = e.output
    if out is None:
        raise RuntimeError(f"{last} gave no answer")
    return out


async def _ask[T: BaseModel](job: Job | None, layer: str, name: str, role: str, schema: type[T], skills: str,
                             temperature: float, message: str) -> T:
    agent = _agent(name, role, schema, skills, temperature, get_model())
    return schema.model_validate(await _run(job, layer, [("START", agent)], message, name))


async def research(job: Job | None, brief: Brief, source: Source, idx: int) -> dict:
    lens, focus = list(LENSES.items())[idx]
    f = await _ask(job, "research", f"researcher_{lens}", "You are a meticulous researcher.", Findings, "", 0.2,
                   f"{material(brief, source)}\n\nLens: {lens}. Find {focus}. Each finding needs a quote copied "
                   "word for word from the source, without timestamps. If there is little, return little.")
    text = _norm(source.text)
    kept = [x.model_dump() for x in f.findings if _norm(x.quote) and _norm(x.quote) in text]
    return {"lens": lens, "findings": kept, "invented": len(f.findings) - len(kept)}


async def strategy(job: Job | None, brief: Brief, source: Source, idx: int, findings: list[dict],
                   past: list[str]) -> dict:
    pattern = PATTERNS[idx % len(PATTERNS)]
    msg = (f"{material(brief, source)}\n\n<findings>{packed(findings)}</findings>\n")
    if past:
        msg += ("Background from this brand's earlier campaigns. It may be out of date: use it for direction, "
                f"and do not state any of it as fact.\n<background>{packed(past)}</background>\n")
    a = await _ask(job, "strategy", f"strategist_{idx}", "You are a senior brand strategist competing with others "
                   "for this brief.", Angle, _skill("hook-patterns"), 0.8,
                   msg + f"\nPitch one angle using the '{pattern}' pattern.")
    return {**a.model_dump(), "hook_pattern": pattern}


async def writing(job: Job | None, brief: Brief, source: Source, idx: int, angles: list[dict]) -> dict:
    """Draft, check, rewrite once. The checks are code, so no reviewer is paid to find a broken draft."""
    angle, one = angles[idx % len(angles)], brief.model_copy(update={"variants": 1})
    msg = (f"{material(one, source)}\n\n<angle>{packed(angle)}</angle>\n\nDraft number {idx + 1}. Write exactly "
           f"one short of about {brief.target_seconds} seconds from this angle, with your own hook. "
           "Copy source_quotes word for word, without timestamps.")
    hard: list[str] = []
    for turn in range(2):
        note = "" if not turn else "\n\nFix exactly these problems:\n- " + "\n- ".join(hard)
        sh = await _ask(job, "writing", f"writer_{idx}", "You are a short-form scriptwriter competing with others.",
                        Short, _skill("hook-patterns") + _skill("short-form-structure", brief.platform), 0.9, msg + note)
        hard, soft = check(ScriptSet(shorts=[sh]), one, source)
        if not hard:
            return {"short": sh.model_dump(), "warnings": soft, "rewrites": turn, "angle": angle["title"]}
    raise SwarmUnsafe("draft broke the rules twice")


async def review(job: Job | None, brief: Brief, source: Source, short: dict) -> dict:
    """A panel of three, in parallel inside this worker (ADK fan-out and join)."""
    model = get_model()
    panel = [_agent(n, f"{role} Review this script before money is spent on it.", Critique,
                    _skill("brand-safety"), 0.0, model) for n, role in PANEL.items()]
    join = JoinNode(name="join")

    def verdict(node_input: dict, ctx: Context) -> dict:
        votes = [Critique.model_validate(v) for v in node_input.values()]
        dims = ("hook", "clarity", "brand_fit", "faithfulness", "safety")
        mid = {d: sorted(getattr(v, d) for v in votes)[len(votes) // 2] for d in dims}
        # Safety and faithfulness take the harshest vote: a lone dissent there matters.
        for d in ("faithfulness", "safety"):
            mid[d] = min(getattr(v, d) for v in votes)
        spread = max(max(getattr(v, d) for v in votes) - min(getattr(v, d) for v in votes) for d in dims)
        return {"scores": mid, "issues": [i for v in votes for i in v.issues][:10], "spread": spread}
    return await _run(job, "review", [("START", tuple(panel), join, verdict)],
                      f"{material(brief, source)}\n\n<scripts>{packed([short])}</scripts>", "verdict")
