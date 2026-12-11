"""Claims jobs from Postgres and runs them. Scale by adding replicas; no coordinator needed.

SF_WORKER_STAGES picks the work: "planning" (AI and network) and "rendering" (CPU) can be scaled apart.
"""
import asyncio
import contextlib
import signal
import time
from datetime import timedelta

import structlog
from opentelemetry import trace
from prometheus_client import start_http_server
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased

from . import audit, maintenance, telemetry
from .budget import BudgetExceeded
from .config import settings
from .coordination import Deferred
from .db import Job, Tenant, init_db, new_id, now, session
from .guardrails import Blocked
from .higgsfield import ProviderError, VideoProvider, provider
from .media.ingest import InputError
from .pipeline import LeaseLost, clean, plan_job, render_job

log = structlog.get_logger("worker")
RUN_OF = {"queued": "planning", "approved": "rendering"}
WAIT_OF = {v: k for k, v in RUN_OF.items()}
# Retrying these would fail the same way again.
PERMANENT = (InputError, ProviderError, BudgetExceeded, PermissionError, Blocked)


def claim() -> Job | None:
    running = [x.strip() for x in settings().worker_stages.split(",")]
    waiting = [WAIT_OF[x] for x in running]
    other = aliased(Job)
    # Fair share: the tenant with the least work in progress goes first, so one tenant's
    # hundred jobs can't make everyone else wait.
    busy = (select(func.count()).select_from(other)
            .where(other.tenant_id == Job.tenant_id, other.status.in_(WAIT_OF), other.lease_until > now())
            .correlate(Job).scalar_subquery())
    with session() as s:
        job = s.scalar(
            select(Job).where(
                or_(Job.status.in_(waiting),
                    and_(Job.status.in_(running), Job.lease_until < now())),  # its worker died
                or_(Job.not_before.is_(None), Job.not_before <= now()),
                Job.tenant_id.in_(select(Tenant.id).where(Tenant.status == "active")),
            ).order_by(busy, Job.created_at).limit(1).with_for_update(skip_locked=True, of=Job))
        if job is None:
            return None
        if job.status in RUN_OF:
            job.attempts = 0
        job.attempts += 1
        if job.attempts > settings().max_attempts:
            job.status, job.error, job.lease_token = "failed", "gave up after repeated crashes", None
            audit.record(s, tenant=job.tenant_id, actor="worker", action="job.poisoned", target=job.id)
            telemetry.JOBS.labels("failed").inc()
            return None
        job.status = RUN_OF.get(job.status, job.status)
        job.lease_token, job.lease_until = new_id(), now() + timedelta(seconds=settings().lease_s)
        return job


async def _heartbeat(job: Job, owner: asyncio.Task) -> None:
    while True:
        await asyncio.sleep(settings().lease_s / 3)
        telemetry.HEARTBEAT.set(time.time())
        try:
            with session() as s:
                row = s.get_one(Job, job.id, with_for_update=True)
                if row.lease_token != job.lease_token:
                    owner.cancel()
                    return
                row.lease_until = now() + timedelta(seconds=settings().lease_s)
        except Exception:  # one database hiccup must not cost us the lease
            log.exception("heartbeat_error")


async def run_one(prov: VideoProvider) -> bool:
    job = claim()
    if job is None:
        return False
    # One trace per stage, so ADK's model spans and our own log lines share an id.
    with trace.get_tracer("shortforge").start_as_current_span(
            f"job.{job.status}", attributes={"job.id": job.id, "request.id": job.request_id or ""}):
        await _run(job, prov)
    return True


async def _run(job: Job, prov: VideoProvider) -> None:
    stage = job.status
    started = time.monotonic()
    with structlog.contextvars.bound_contextvars(job=job.id, tenant=job.tenant_id, stage=stage,
                                                 attempt=job.attempts, request_id=job.request_id):
        log.info("stage_start")
        work = asyncio.create_task((plan_job if stage == "planning" else render_job)(job, prov))
        beat = asyncio.create_task(_heartbeat(job, work))
        try:
            await work
            telemetry.JOBS.labels(job.status).inc()
            log.info("stage_done", status=job.status, seconds=round(time.monotonic() - started, 1))
        except LeaseLost:
            log.warning("lease_lost")
        except asyncio.CancelledError:
            if beat.done():  # cancelled by the heartbeat: someone else took over
                log.warning("lease_lost")
            else:
                raise
        except Exception as e:  # noqa: BLE001 - top of the job; _fail logs and classifies it
            _fail(job, e)
        finally:
            beat.cancel()
            telemetry.STAGE.labels(stage).observe(time.monotonic() - started)
            clean(job.id)


def _root(e: BaseException) -> BaseException:
    """ADK wraps exceptions raised in plugins and nodes; find one we recognise."""
    cur: BaseException | None = e
    while cur is not None:
        if isinstance(cur, (*PERMANENT, Deferred)):
            return cur
        cur = cur.__cause__ or cur.__context__
    return e


def _fail(job: Job, e: Exception) -> None:
    from .agents.workflow import UnsafeScript
    root = _root(e)
    with session() as s:
        row = s.get_one(Job, job.id, with_for_update=True)
        if row.lease_token != job.lease_token:
            return
        if isinstance(root, Deferred) and now() - row.created_at < timedelta(hours=settings().job_max_age_h):
            log.warning("deferred", reason=str(root), seconds=root.seconds)
            row.status, row.lease_token = WAIT_OF[job.status], None
            row.not_before, row.error = now() + timedelta(seconds=root.seconds), f"waiting: {root}"
            telemetry.JOBS.labels("deferred").inc()
            return
        safe = isinstance(root, (*PERMANENT, UnsafeScript, Deferred))
        final = safe or job.attempts >= settings().max_attempts
        log.error("stage_failed", final=final, exc_info=e)
        # Only messages written for users are shown to them; the rest stays in the logs.
        row.error = str(root) if safe else "internal error; see logs"
        if final:
            row.status, row.lease_token = "failed", None
            telemetry.JOBS.labels("failed").inc()
            audit.record(s, tenant=job.tenant_id, actor="worker", action="job.failed",
                         target=job.id, error=type(root).__name__)
        else:
            row.lease_until = now() + timedelta(seconds=5 * 2**job.attempts)  # retried on expiry


async def loop() -> None:
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    prov = provider()
    chores = asyncio.create_task(maintenance.loop(prov))
    while not stop.is_set():  # on SIGTERM: finish the current job, then exit
        try:
            busy = await run_one(prov)
        except Exception:  # e.g. database briefly down: log, wait, carry on
            log.exception("worker_loop_error")
            busy = False
        if not busy:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), settings().poll_s)
    chores.cancel()


def main() -> None:
    telemetry.setup("worker")
    init_db()
    start_http_server(settings().metrics_port)
    log.info("worker_ready", mode=settings().mode, stages=settings().worker_stages)
    asyncio.run(loop())


if __name__ == "__main__":
    main()
