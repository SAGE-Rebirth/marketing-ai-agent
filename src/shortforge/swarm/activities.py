"""What swarm workers do. Every activity can safely run twice: finished work is returned, not redone."""
import asyncio
import contextlib
import functools
import os
import socket
import statistics as st
import time
from datetime import timedelta

import structlog
from opentelemetry import trace
from sqlalchemy import select
from temporalio import activity
from temporalio.exceptions import ApplicationError

from .. import audit, budget, pipeline, telemetry
from ..agents.workflow import PASS_MARK, UnsafeScript, passed
from ..budget import BudgetExceeded
from ..checks import _norm
from ..coordination import Deferred, flag
from ..db import AgentRun, Job, LayerRun, Tenant, now, session
from ..guardrails import Blocked
from ..higgsfield import ProviderError, provider
from ..media.ingest import InputError
from ..schemas import Brief, Critique, Plan, Short, Source, Strategy
from . import agents, knowledge
from .layers import BY_NAME, LENSES, PATTERNS, size

log = structlog.get_logger("swarm")
WORKER = f"{socket.gethostname()}:{os.getpid()}"
# Retrying these would fail the same way. Their messages are written for users.
FINAL = (InputError, ProviderError, BudgetExceeded, Blocked, UnsafeScript, agents.SwarmUnsafe)
MAX_TRIES = 5
LIVE = ("planning", "swarming", "needs_review")


class Stopped(Exception):
    """The job was rejected, erased or failed meanwhile."""


class LayerFailed(Exception):
    pass


def _root(e: BaseException, kinds: tuple) -> BaseException | None:
    cur: BaseException | None = e
    while cur is not None:
        if isinstance(cur, kinds):
            return cur
        cur = cur.__cause__ or cur.__context__
    return None


def swarm_activity(fn):
    """Heartbeats, tracing, log context, and errors that carry a type but never any content."""
    @activity.defn(name=fn.__name__)
    @functools.wraps(fn)
    async def wrapped(job_id: str, *args):
        async def beat():
            while True:
                activity.heartbeat()
                await asyncio.sleep(5)
        pulse = asyncio.create_task(beat())
        with session() as s:
            job = s.get(Job, job_id)
        rid = job.request_id if job else None
        try:
            with structlog.contextvars.bound_contextvars(job=job_id, request_id=rid, step=fn.__name__), \
                    trace.get_tracer("shortforge").start_as_current_span(
                        f"swarm.{fn.__name__}", attributes={"job.id": job_id, "swarm.args": str(args)}):
                return await fn(job_id, *args)
        except Exception as e:
            if isinstance(wait := _root(e, (Deferred,)), Deferred):
                raise ApplicationError("waiting", type="Deferred",
                                       next_retry_delay=timedelta(seconds=min(wait.seconds, 60))) from None
            if final := _root(e, (*FINAL, Stopped, LayerFailed)):
                _remember(job_id, final)
                raise ApplicationError(type(final).__name__, type=type(final).__name__, non_retryable=True) from None
            log.exception("activity_failed", step=fn.__name__)
            # The workflow retries without limit so that an outage only ever waits; a bug stops here.
            raise ApplicationError(type(e).__name__, type=type(e).__name__,
                                   non_retryable=activity.info().attempt >= MAX_TRIES) from None
        finally:
            pulse.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await pulse
    return wrapped


def _remember(job_id: str, e: BaseException) -> None:
    """Keep the readable reason in our database, where it can be erased, not in Temporal's history."""
    if isinstance(e, Stopped):
        return
    with session() as s:
        job = s.get(Job, job_id, with_for_update=True)
        if job and job.status in LIVE:
            job.error = str(e)


def _load(s, job_id: str, *, lock: bool = False) -> Job:
    job = s.get(Job, job_id, with_for_update=lock)
    if job is None or job.status not in LIVE:
        raise Stopped(job.status if job else "gone")
    return job


def _context(job_id: str) -> tuple[Job, Brief, Source]:
    with session() as s:
        job = _load(s, job_id)
        return job, Brief.model_validate(job.brief), Source.model_validate(job.source)


def _outputs(s, job_id: str, layer: str) -> list[AgentRun]:
    return list(s.scalars(select(AgentRun).where(
        AgentRun.job_id == job_id, AgentRun.layer == layer, AgentRun.status == "done").order_by(AgentRun.idx)))


@swarm_activity
async def intake(job_id: str) -> None:
    with session() as s:
        job = _load(s, job_id)
        if job.source:
            return
    source, warnings = await pipeline.read_source(job)
    await pipeline.share_source(job, source)
    with session() as s:
        row = _load(s, job_id, lock=True)
        row.source, row.error = source.model_dump(), None
        s.merge(LayerRun(job_id=job_id, layer="intake", status="done", score=1.0, finished_at=now(),
                         detail={"warnings": warnings, "chars": len(source.text)}))
    pipeline.clean(job_id)


@swarm_activity
async def open_layer(job_id: str, layer: str) -> int:
    with session() as s:
        job = _load(s, job_id)
        if flag(s, budget.PAUSED):
            raise Deferred("spending is paused by the operator")
        if s.get_one(Tenant, job.tenant_id).status != "active":
            raise Deferred("this account is suspended")
        brief = Brief.model_validate(job.brief)
        n = size(layer, brief.variants, len(_outputs(s, job_id, "writing")))
        if s.get(LayerRun, (job_id, layer)) is None:
            s.add(LayerRun(job_id=job_id, layer=layer, status="running", detail={"agents": n}))
        return n


@swarm_activity
async def run_agent(job_id: str, layer: str, idx: int) -> None:
    rid = f"{job_id}:{layer}:{idx}"
    with session() as s:
        run = s.get(AgentRun, rid)
        if run and run.status != "running":
            return  # finished before a crash; don't pay again
        if run is None:
            run = AgentRun(id=rid, job_id=job_id, layer=layer, idx=idx, agent=layer, status="running", attempts=0,
                           cached=False, ms=0, worker=WORKER)
            s.add(run)
        run.attempts += 1
        run.worker = WORKER
        if run.attempts > MAX_TRIES:  # keeps hanging, or keeps taking its machine down
            run.status, run.error = "failed", "GaveUp"
            return
    job, brief, source = _context(job_id)
    started, status, out, err, cached = time.perf_counter(), "done", None, None, False
    telemetry.AGENTS.labels(layer).inc()
    try:
        out, cached = await _think(job, brief, source, layer, idx)
    except Exception as e:
        known = _root(e, (*FINAL, Deferred, Stopped))
        # Not finished: let Temporal retry it, here or on another machine.
        if isinstance(known, Deferred):
            with session() as s:
                s.get_one(AgentRun, rid).attempts -= 1  # waiting isn't trying
        if isinstance(known, (Deferred, Stopped)) or (known is None and run.attempts < 3):
            raise
        status, err = "failed", type(known or e).__name__
        if isinstance(known, BudgetExceeded):
            _finish_run(rid, status, None, err, started, cached)
            raise  # out of budget: the whole job should stop, not just this agent
        log.warning("agent_failed", layer=layer, idx=idx, error=err)
    finally:
        telemetry.AGENTS.labels(layer).dec()
    _finish_run(rid, status, out, err, started, cached)
    telemetry.AGENT_RUNS.labels(layer, status).inc()


def _finish_run(rid, status, out, err, started, cached) -> None:
    ctx = trace.get_current_span().get_span_context()
    with session() as s:
        run = s.get_one(AgentRun, rid)
        run.status, run.output, run.error, run.cached = status, out, err, cached
        run.ms = int((time.perf_counter() - started) * 1000)
        run.trace_id = f"{ctx.trace_id:032x}" if ctx.is_valid else None


async def _think(job: Job, brief: Brief, source: Source, layer: str, idx: int) -> tuple[dict, bool]:
    tid = job.tenant_id
    if layer == "research":
        # Two campaigns on the same source need this answer once. VERSION invalidates old answers.
        key = knowledge.cache_key(tid, "research", VERSION, list(LENSES)[idx], brief.audience, brief.goal, brief.brand, source.text)
        out, cached = await knowledge.once(key, tid, job.id, lambda: agents.research(job, brief, source, idx),
                                           good=lambda v: bool(v["findings"]) and not v["invented"])
        for f in out["findings"]:
            knowledge.publish(tid, brief.brand, job.id, out["lens"], f["claim"], f["quote"])
        return out, cached
    if layer == "strategy":
        with session() as s:
            found = [f for r in _outputs(s, job.id, "research") for f in r.output["findings"]]
        past = [k.claim for k in knowledge.search(tid, brief.brand, f"{brief.goal} {brief.audience} {source.text[:500]}",
                                                  exclude_job=job.id)]
        past += pipeline.liked_hooks(tid, brief.brand)
        return await agents.strategy(job, brief, source, idx, found, past), False
    if layer == "writing":
        with session() as s:
            angles = [r.output for r in _outputs(s, job.id, "strategy")]
        return await agents.writing(job, brief, source, idx, angles), False
    with session() as s:
        draft = _outputs(s, job.id, "writing")[idx]
    return {"draft": draft.idx, **await agents.review(job, brief, source, draft.output["short"])}, False


VERSION = 1  # bump when research prompts change


def score(layer: str, runs: list[AgentRun], launched: int) -> float:
    """0-1: how good this layer's work is, measured without a model wherever possible."""
    if not runs:
        return 0.0
    if layer == "research":  # share of findings that are real quotes
        kept, made_up = sum(len(r.output["findings"]) for r in runs), sum(r.output["invented"] for r in runs)
        return kept / (kept + made_up) if kept + made_up else 0.0
    if layer == "strategy":  # how different the pitches are from each other
        return len({_norm(r.output["title"]) for r in runs}) / launched
    if layer == "writing":  # drafts that survived the checks, less a little for needing a rewrite
        return (len(runs) - 0.25 * sum(r.output["rewrites"] for r in runs)) / launched
    return st.mean(st.mean(r.output["scores"].values()) for r in runs) / 5


@swarm_activity
async def close_layer(job_id: str, layer: str) -> None:
    spec = BY_NAME[layer]
    with session() as s:
        job = _load(s, job_id)
        lr = s.get_one(LayerRun, (job_id, layer))
        if lr.status != "running":
            return
        runs, launched = _outputs(s, job_id, layer), lr.detail["agents"]
        lr.score, lr.finished_at = round(score(layer, runs, launched), 3), now()
        everyone = s.scalars(select(AgentRun).where(AgentRun.job_id == job_id, AgentRun.layer == layer)).all()
        wall, busy = (lr.finished_at - lr.started_at).total_seconds(), sum(r.ms for r in everyone) / 1000
        ok = bool(runs) and len(runs) >= spec.quorum * launched and lr.score >= spec.min_score
        lr.status = "done" if ok else "failed"
        lr.detail = {**lr.detail, "succeeded": len(runs), "from_cache": sum(r.cached for r in runs),
                     "seconds": round(wall, 2), "agent_seconds": round(busy, 2),
                     "workers": len({r.worker for r in everyone})}
        audit.record(s, tenant=job.tenant_id, actor="swarm", action="layer.closed", target=job_id, layer=layer,
                     passed=ok, score=lr.score, agents=launched, succeeded=len(runs))
        telemetry.LAYER_SECONDS.labels(layer).observe(wall)
        telemetry.LAYER_SCORE.labels(layer).observe(lr.score)
        log.info("layer_closed", layer=layer, passed=ok, score=lr.score, **{k: lr.detail[k] for k in (
            "agents", "succeeded", "from_cache", "seconds", "agent_seconds")})
    if not ok:
        raise LayerFailed(f"the {layer} step didn't meet its quality bar")


@swarm_activity
async def ask_person(job_id: str, layer: str) -> None:
    with session() as s:
        job = _load(s, job_id, lock=True)
        s.get_one(LayerRun, (job_id, layer)).status = "needs_review"
        job.status = "needs_review"
        audit.record(s, tenant=job.tenant_id, actor="swarm", action="review.requested", target=job_id, layer=layer)


@swarm_activity
async def resume(job_id: str) -> None:
    with session() as s:
        _load(s, job_id, lock=True).status = "swarming"


@swarm_activity
async def stop(job_id: str, status: str) -> None:
    with session() as s:
        job = _load(s, job_id, lock=True)
        job.status = status
        audit.record(s, tenant=job.tenant_id, actor="swarm", action=f"job.{status}", target=job_id)
    telemetry.JOBS.labels(status).inc()


def choose(drafts: list[AgentRun], reviews: list[AgentRun], variants: int) -> tuple[list[Short], Critique, list[str]]:
    """The tournament: best-scoring drafts with clearly different hooks. Code decides, not a model."""
    by_draft = {r.output["draft"]: r.output for r in reviews}
    ranked = []
    for d in drafts:
        if v := by_draft.get(d.idx):
            c = Critique(**v["scores"], issues=v["issues"])
            ranked.append((passed(c), sum(v["scores"].values()), Short.model_validate(d.output["short"]), c,
                           d.output["warnings"], v["spread"]))
    ranked.sort(key=lambda x: (-x[0], -x[1]))
    picked: list[tuple] = []
    for r in ranked:
        if len(picked) < variants and all(_norm(r[2].hook) != _norm(p[2].hook) for p in picked):
            picked.append(r)
    if not picked:
        raise LayerFailed("no draft could be reviewed")
    warnings = [w for p in picked for w in p[4]]
    if len(picked) < variants:
        warnings.insert(0, f"only {len(picked)} of {variants} variants were different enough to keep")
    if not all(p[0] for p in picked):
        warnings.insert(0, "the review panel was not fully satisfied")
    if any(p[5] >= 3 for p in picked):
        warnings.insert(0, "reviewers strongly disagreed about at least one variant; read it yourself")
    worst = Critique(**{k: min(getattr(p[3], k) for p in picked) for k in PASS_MARK},
                     issues=[i for p in picked for i in p[3].issues][:10])
    return [p[2] for p in picked], worst, warnings


@swarm_activity
async def finish(job_id: str) -> None:
    job, brief, source = _context(job_id)
    with session() as s:
        shorts, critique, warnings = choose(_outputs(s, job_id, "writing"), _outputs(s, job_id, "review"), brief.variants)
        angles = [r.output for r in _outputs(s, job_id, "strategy")]
        intake_run = s.get_one(LayerRun, (job_id, "intake"))
        warnings = intake_run.detail["warnings"] + warnings
    plan = Plan(strategy=Strategy(audience_insight=angles[0]["rationale"], core_message=angles[0]["title"],
                                  angles=angles[:4]),
                shorts=shorts, critique=critique, revisions=0, passed=passed(critique), warnings=warnings)
    plan = await pipeline.price_plan(job, plan, await pipeline.localise(job_id, source), provider())
    with session() as s:
        row = _load(s, job_id, lock=True)
        row.plan, row.status, row.error = plan.model_dump(), "awaiting_approval", None
        pipeline.audit_plan(s, row, plan)
    telemetry.JOBS.labels("awaiting_approval").inc()
    pipeline.clean(job_id)


@swarm_activity
async def fail(job_id: str, kind: str, where: str) -> None:
    with session() as s:
        job = s.get(Job, job_id, with_for_update=True)
        if job is None or job.status not in LIVE:
            return
        job.status, job.error = "failed", job.error or "internal error; see logs"
        for lr in s.scalars(select(LayerRun).where(LayerRun.job_id == job_id, LayerRun.status == "running")):
            lr.status, lr.finished_at = "failed", now()
        audit.record(s, tenant=job.tenant_id, actor="swarm", action="job.failed", target=job_id, error=kind, at=where)
    telemetry.JOBS.labels("failed").inc()


ALL = [intake, open_layer, run_agent, close_layer, ask_person, resume, stop, finish, fail]
__all__ = ["ALL", "PATTERNS", "choose", "score"]
