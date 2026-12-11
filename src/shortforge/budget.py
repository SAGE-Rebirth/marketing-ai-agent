"""Spend control. Money moves only through here.

Approval reserves the full estimate under a cluster-wide lock, so simultaneous approvals on
different replicas can't both squeeze under a limit. Each shot re-checks before submission.
"""
from datetime import datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import settings
from .coordination import Deferred, flag
from .db import Cost, Job, Tenant, lock, now
from .plans import Plan, limits
from .telemetry import COST, SPEND_RATIO

ACTIVE = ("approved", "rendering")
PAUSED = "spend_paused"


class BudgetExceeded(Exception):
    pass


def month_start() -> datetime:
    return now().replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def plan_of(s: Session, tenant_id: str) -> Plan:
    return limits(s.scalar(select(Tenant.plan).where(Tenant.id == tenant_id)) or "free")


def spent(s: Session, *, job_id: str | None = None, tenant_id: str | None = None, plan: str | None = None,
          kind: str | None = None, hours: int | None = None, since: datetime | None = None) -> float:
    q = select(func.coalesce(func.sum(Cost.usd), 0.0))
    if job_id:
        q = q.where(Cost.job_id == job_id)
    if tenant_id:
        q = q.where(Cost.tenant_id == tenant_id)
    if plan:
        q = q.where(Cost.tenant_id.in_(select(Tenant.id).where(Tenant.plan == plan)))
    if kind:
        q = q.where(Cost.kind == kind)
    since = since or (now() - timedelta(hours=hours) if hours else None)
    if since:
        q = q.where(Cost.created_at > since)
    return float(s.scalar(q) or 0.0)


def _reserved(s: Session, exclude: str, *, tenant_id: str | None = None, plan: str | None = None) -> float:
    """Approved but not yet spent. Money already spent is counted once, from the ledger."""
    q = select(Job).where(Job.status.in_(ACTIVE), Job.id != exclude)
    if tenant_id:
        q = q.where(Job.tenant_id == tenant_id)
    if plan:
        q = q.where(Job.tenant_id.in_(select(Tenant.id).where(Tenant.plan == plan)))
    return sum(max(0.0, j.approved_usd - spent(s, job_id=j.id, kind="video")) for j in s.scalars(q))


def reserve(s: Session, job: Job, usd: float) -> None:
    if flag(s, PAUSED):
        raise BudgetExceeded("spending is paused by the operator")
    cfg, p, tid = settings(), plan_of(s, job.tenant_id), job.tenant_id
    if usd > p.job_usd:
        raise BudgetExceeded(f"${usd:.2f} is over the per-job limit of ${p.job_usd:.2f}")
    lock(s, 727003)
    mine, everyone = _reserved(s, job.id, tenant_id=tid), _reserved(s, job.id)
    checks = [
        ("daily", spent(s, tenant_id=tid, hours=24) + mine, p.daily_usd),
        ("monthly", spent(s, tenant_id=tid, since=month_start()) + mine, p.monthly_usd),
        ("platform", spent(s, hours=24) + everyone, cfg.platform_daily_usd),
    ]
    if p.name == "free":
        pool = spent(s, plan="free", hours=24) + _reserved(s, job.id, plan="free")
        checks.append(("free-tier", pool, cfg.free_pool_daily_usd))
    SPEND_RATIO.labels("tenant_daily").set((checks[0][1] + usd) / p.daily_usd)
    SPEND_RATIO.labels("platform_daily").set((checks[2][1] + usd) / cfg.platform_daily_usd)
    if p.name == "free" and cfg.free_pool_daily_usd:
        SPEND_RATIO.labels("free_pool_daily").set((checks[3][1] + usd) / cfg.free_pool_daily_usd)
    for name, used, cap in checks:
        if used + usd > cap + 1e-9:
            # Tenants learn their own numbers, not the platform's.
            detail = f": ${used:.2f} of ${cap:.2f} used" if name in ("daily", "monthly") else ""
            raise BudgetExceeded(f"${usd:.2f} would pass the {name} limit{detail}")
    job.approved_usd, job.approved_at = usd, now()


def check_shot(s: Session, job: Job, usd: float, in_flight: float) -> None:
    if flag(s, PAUSED):
        raise Deferred("spending is paused by the operator", 300)
    total = spent(s, job_id=job.id, kind="video") + in_flight + usd
    if total > job.approved_usd + 0.005:
        raise BudgetExceeded(f"shot would bring the job to ${total:.2f}; ${job.approved_usd:.2f} approved")


def book(s: Session, job: Job, kind: str, ref: str, usd: float, *, flow: str, **detail) -> None:
    if s.scalar(select(Cost.id).where(Cost.kind == kind, Cost.ref == ref)):
        return
    s.add(Cost(tenant_id=job.tenant_id, job_id=job.id, kind=kind, ref=ref, usd=usd, flow=flow, detail=detail))
    COST.labels(kind, flow).inc(usd)


def book_compute(s: Session, job: Job, flow: str, seconds: float, ref: str) -> None:
    book(s, job, "compute", ref, seconds / 3600 * settings().compute_usd_per_hour, flow=flow,
         seconds=round(seconds, 2))


def breakdown(s: Session, by: str, *, tenant_id: str | None = None, job_id: str | None = None,
              since: datetime | None = None) -> list[dict]:
    col = {"flow": Cost.flow, "kind": Cost.kind, "job": Cost.job_id,
           "day": func.date(Cost.created_at), "tenant": Cost.tenant_id}[by]
    q = select(col, func.sum(Cost.usd), func.count()).group_by(col).order_by(func.sum(Cost.usd).desc())
    if tenant_id:
        q = q.where(Cost.tenant_id == tenant_id)
    if job_id:
        q = q.where(Cost.job_id == job_id)
    if since:
        q = q.where(Cost.created_at > since)
    return [{by: str(k), "usd": round(float(u), 6), "entries": n} for k, u, n in s.execute(q)]
