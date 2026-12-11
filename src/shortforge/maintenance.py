"""Housekeeping. Every worker tries; a cluster-wide lock lets exactly one succeed."""
import asyncio
import contextlib
import shutil
import time
from datetime import timedelta

import structlog
from sqlalchemy import delete, func, select, update

from . import audit, budget, telemetry
from .agents.workflow import forget
from .config import settings
from .coordination import flag
from .db import AgentRun, Cost, Job, RateWindow, Rating, Shot, now, session, try_lock
from .storage import storage
from .swarm import knowledge

log = structlog.get_logger("maintenance")
TERMINAL = ("done", "partial", "failed", "rejected", "expired")
WAITING = ("queued", "approved")


async def erase(job_id: str, *, everything: bool = False) -> None:
    """Delete media and AI transcripts. With `everything`, also the brief, scripts and reviewers'
    details. Cost and audit rows stay: they hold no content, and the books must balance."""
    with session() as s:
        job = s.get_one(Job, job_id)
    await asyncio.to_thread(storage().delete_job, job_id)
    await forget(job.tenant_id, job_id)
    with session() as s:
        row = s.get_one(Job, job_id, with_for_update=True)
        for r in s.scalars(select(AgentRun).where(AgentRun.job_id == job_id)):
            r.output = None
        knowledge.forget(s, job_id)
        row.source, row.files, row.outputs, row.purged_at = None, [], [], now()
        s.execute(update(Shot).where(Shot.job_id == job_id).values(path=None, payload={}))
        if everything:
            row.brief = {"brand": "[erased]", "source_kind": row.brief["source_kind"]}
            row.plan, row.error = None, None  # an error may quote the script
            s.execute(update(Rating).where(Rating.job_id == job_id).values(email="", comment=""))


async def run(provider) -> None:
    with session() as guard:
        if not try_lock(guard, 727005):
            return
        with session() as s:
            old = now() - timedelta(days=settings().approval_days)
            for job in s.scalars(select(Job).where(Job.status == "awaiting_approval", Job.updated_at < old)
                                 .with_for_update(skip_locked=True)):
                job.status = "expired"
                audit.record(s, tenant=job.tenant_id, actor="system", action="job.expired", target=job.id)
            # Backstop: the orchestrator normally ends every swarm itself.
            lost = now() - timedelta(days=settings().approval_days + 1)
            for job in s.scalars(select(Job).where(Job.status.in_(("swarming", "needs_review")), Job.updated_at < lost)
                                 .with_for_update(skip_locked=True)):
                job.status, job.error = "failed", "the agent swarm stopped responding"
                audit.record(s, tenant=job.tenant_id, actor="system", action="job.failed", target=job.id, error="Lost")
            knowledge.prune(s)
            s.execute(delete(RateWindow).where(RateWindow.window < int(time.time()) // 60 - 60))
            cutoff = now() - timedelta(days=settings().retention_days)
            stale = s.scalars(select(Job.id).where(Job.status.in_(TERMINAL), Job.purged_at.is_(None),
                                                   Job.updated_at < cutoff).limit(20)).all()
        for jid in stale:
            await erase(jid)
            log.info("retention_erased", job=jid)
        await reconcile(provider)


async def reconcile(provider) -> None:
    """True up the books: a failed job may have left a generation running that we were charged for."""
    with session() as s:
        loose = s.execute(
            select(Shot, Job).join(Job, Job.id == Shot.job_id)
            .where(Shot.status == "submitted", Job.status.in_(TERMINAL),
                   ~select(Cost.id).where(Cost.kind == "video", Cost.ref == Shot.key).exists())
            .limit(20)).all()
    for shot, job in loose:
        status = await provider.peek(shot.request_id)
        if status in ("queued", "in_progress"):
            continue
        with session() as s:
            s.get_one(Shot, shot.key).status = "reconciled" if status == "completed" else status
            if status == "completed":
                budget.book(s, job, "video", shot.key, shot.usd, flow="video.reconciled")
                audit.record(s, tenant=job.tenant_id, actor="system", action="cost.reconciled",
                             target=shot.key, usd=shot.usd)
                log.warning("cost_reconciled", job=job.id, shot=shot.key, usd=shot.usd)


def sweep_scratch(max_age_h: float = 24) -> None:
    """A killed worker can't clean up after itself, so its half-finished media is cleared here."""
    cutoff = time.time() - max_age_h * 3600
    for d in (settings().data_dir / "work").glob("*/*"):
        with contextlib.suppress(OSError):  # another worker may be sweeping too
            if d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
                d.parent.rmdir()  # only succeeds when empty


def gauges() -> None:
    telemetry.HEARTBEAT.set(time.time())
    with session() as s:
        n, oldest = s.execute(select(func.count(), func.min(Job.updated_at))
                              .where(Job.status.in_(WAITING))).one()
        telemetry.PAUSED.set(flag(s, budget.PAUSED) is not None)
        swarms = s.execute(select(Job.updated_at, func.max(AgentRun.updated_at))
                           .outerjoin(AgentRun, AgentRun.job_id == Job.id)
                           .where(Job.status == "swarming").group_by(Job.id, Job.updated_at)).all()
    telemetry.SWARM_IDLE.set(max(((now() - max(a, b or a)).total_seconds() for a, b in swarms), default=0))
    telemetry.QUEUE.set(n)
    telemetry.OLDEST.set((now() - oldest).total_seconds() if oldest else 0)


def verify_audit() -> bool:
    with session() as s:
        ok, n = audit.verify(s)
    telemetry.AUDIT_BROKEN.set(not ok)
    if not ok:
        log.error("audit_chain_broken", seq=n)
    return ok


async def loop(provider) -> None:
    """Runs beside the job loop, so a long render doesn't starve it."""
    last_verify = 0.0
    while True:
        try:
            gauges()
            await run(provider)
            if not last_verify or time.monotonic() - last_verify > 300:
                await asyncio.to_thread(verify_audit)
                await asyncio.to_thread(sweep_scratch)
                last_verify = time.monotonic()
        except Exception:
            log.exception("maintenance_error")
        await asyncio.sleep(15)
