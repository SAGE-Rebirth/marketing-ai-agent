"""What each plan may use. The free plan is designed so its worst case is affordable:

one free tenant can cost at most `monthly_usd`, and every free tenant together at most
SF_FREE_POOL_DAILY_USD a day. SF_* limits are ceilings on top: the lower number always wins.
"""
from dataclasses import dataclass

from .config import settings


@dataclass(frozen=True)
class Plan:
    name: str
    jobs_per_month: int
    active_jobs: int
    variants: int
    seconds: int
    requests_per_min: int
    upload_mb: int
    job_usd: float
    daily_usd: float
    monthly_usd: float
    llm_job_usd: float
    watermark: bool
    swarm: bool          # may launch agent swarms
    agents: int          # most agents one job may run at once


PLANS = {p.name: p for p in (
    Plan("free", jobs_per_month=3, active_jobs=1, variants=2, seconds=15, requests_per_min=60,
         upload_mb=50, job_usd=2, daily_usd=2, monthly_usd=4, llm_job_usd=0.05, watermark=True, swarm=False, agents=0),
    Plan("pro", jobs_per_month=100, active_jobs=10, variants=4, seconds=60, requests_per_min=300,
         upload_mb=300, job_usd=15, daily_usd=50, monthly_usd=400, llm_job_usd=0.50, watermark=False, swarm=True, agents=8),
)}


def limits(name: str) -> Plan:
    """Unknown plan names fall back to the tightest plan rather than to no limits."""
    from dataclasses import replace
    p, c = PLANS.get(name, PLANS["free"]), settings()
    return replace(p, job_usd=min(p.job_usd, c.job_max_usd), daily_usd=min(p.daily_usd, c.tenant_daily_usd),
                   llm_job_usd=min(p.llm_job_usd, c.llm_job_cap_usd), upload_mb=min(p.upload_mb, c.max_upload_mb))
