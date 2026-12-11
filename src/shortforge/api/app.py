"""HTTP API, founder review page and operator console."""
import asyncio
import contextlib
import functools
import hashlib
import json
import re
import tempfile
from pathlib import Path
from typing import Annotated

import anyio.from_thread
import structlog
from botocore.exceptions import ClientError
from fastapi import FastAPI, Form, Header, HTTPException, Query, Request
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    StreamingResponse,
)
from fastapi.templating import Jinja2Templates
from prometheus_client import start_http_server
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from .. import audit, budget, telemetry
from ..config import settings
from ..coordination import Deferred, flag
from ..db import (
    SCOPES,
    AgentRun,
    ApiKey,
    Audit,
    Job,
    LayerRun,
    Rating,
    Tenant,
    init_db,
    lock,
    new_id,
    session,
)
from ..guardrails import Blocked, screen_brief
from ..maintenance import TERMINAL, erase
from ..schemas import Brief, RatingIn
from ..security import hash_key, review_query, review_valid
from ..storage import key as storage_key
from ..storage import storage
from ..swarm import client as swarm
from ..swarm.layers import BY_NAME
from .http import Approver, Reader, Writer, install, rate_limit_ip

log = structlog.get_logger("api")
MAX_FILES, MAX_RATINGS = 10, 50
SUFFIXES = {
    "podcast": {".mp3", ".wav", ".m4a", ".mp4", ".mov", ".webm", ".mkv", ".ogg", ".flac", ".aac"},
    "images": {".jpg", ".jpeg", ".png", ".webp"},
}
templates = Jinja2Templates(Path(__file__).parent / "templates")
ERRORS: dict[int | str, dict] = {
    c: {"description": d, "content": {"application/problem+json": {}}} for c, d in {
        400: "Malformed request", 401: "Missing or invalid API key", 403: "Key lacks permission, or account suspended",
        411: "Content-Length required", 413: "Too large", 422: "Invalid input", 429: "Rate limited", 503: "Temporarily unavailable"}.items()}
app = FastAPI(title="ShortForge", version="0.3.0", responses=ERRORS, description=(
    "Plans and renders vertical marketing shorts. Nothing is bought until a key with the "
    "`approve` permission approves the quoted price."))
install(app)


def bootstrap() -> None:
    init_db()
    secret = settings().bootstrap_api_key
    if not secret:
        return
    h = hash_key(secret.get_secret_value())
    with session() as s:
        lock(s, 727006)  # replicas start together
        if not s.scalar(select(ApiKey).where(ApiKey.key_hash == h)):
            t = Tenant(id=new_id(), name=f"default-{new_id()[:6]}", plan="pro")
            s.add(t)
            s.flush()
            s.add(ApiKey(tenant_id=t.id, name="bootstrap", key_hash=h, scopes=list(SCOPES)))
            audit.record(s, tenant=t.id, actor="system", action="tenant.created", target=t.id)


_ID = re.compile(r"[0-9a-f]{32}")


def own(s, t, job_id: str, *, lock_row: bool = False) -> Job:
    # Postgres refuses a NUL byte with an error, so malformed ids must not reach it.
    job = s.get(Job, job_id, with_for_update=lock_row) if _ID.fullmatch(job_id) else None
    if job is None or job.tenant_id != t.id:
        raise HTTPException(404, "job not found")  # same answer either way, so ids can't be probed
    return job


def problems(*codes: int) -> dict:
    names = {402: "Spend or plan limit reached", 404: "Not found", 409: "Wrong state for this action",
             415: "Unsupported file type"}
    return {c: {"description": names[c], "content": {"application/problem+json": {}}} for c in codes}


def view(s, j: Job) -> dict:
    flows = budget.breakdown(s, "flow", job_id=j.id)
    out = {"id": j.id, "status": j.status, "brief": j.brief, "plan": j.plan, "error": j.error,
           "approved_usd": j.approved_usd, "request_id": j.request_id,
           "cost_usd": {"total": round(sum(f["usd"] for f in flows), 6),
                        "by_flow": {f["flow"]: f["usd"] for f in flows}},
           "outputs": [{k: v for k, v in o.items() if k not in ("key", "path")} for o in j.outputs or []],
           "created_at": j.created_at}
    if j.status in ("done", "partial") and not j.purged_at:
        out["review_url"] = f"{settings().public_url}/r/{j.id}?{review_query(j.id)}"
    return out


# ---------- jobs ----------

def _quota(s, t, brief: Brief) -> None:
    """Plan limits. Called under a per-tenant lock so parallel requests can't slip past."""
    p = t.plan
    if brief.variants > p.variants:
        raise HTTPException(402, f"the {p.name} plan allows {p.variants} variants")
    if brief.target_seconds > p.seconds:
        raise HTTPException(402, f"the {p.name} plan allows {p.seconds}-second shorts")
    if flag(s, budget.PAUSED):
        raise HTTPException(402, "new work is paused by the operator")
    if brief.mode == "swarm" and not p.swarm:
        raise HTTPException(402, f"agent swarms aren't part of the {p.name} plan")
    active = s.scalar(select(func.count()).select_from(Job).where(
        Job.tenant_id == t.id, Job.status.not_in((*TERMINAL, "awaiting_approval"))))
    if active >= p.active_jobs:
        raise HTTPException(429, f"the {p.name} plan allows {p.active_jobs} jobs at a time", {"Retry-After": "60"})
    used = s.scalar(select(func.count()).select_from(Job).where(
        Job.tenant_id == t.id, Job.created_at >= budget.month_start(), Job.status != "failed"))
    if used >= p.jobs_per_month:
        raise HTTPException(402, f"the {p.name} plan includes {p.jobs_per_month} jobs a month, all used")
    if budget.spent(s, tenant_id=t.id, hours=24) >= p.daily_usd:
        raise HTTPException(402, "daily spend limit reached")
    if p.name == "free" and budget.spent(s, plan="free", hours=24) >= settings().free_pool_daily_usd:
        raise HTTPException(402, "free usage is fully booked today; try again tomorrow")


_FORM = {"requestBody": {"required": True, "content": {"multipart/form-data": {"schema": {
    "type": "object", "required": ["brief"], "properties": {
        "brief": {"type": "string", "description": "A Brief, as JSON"},
        "files": {"type": "array", "items": {"type": "string", "format": "binary"}}}}}}}}


@app.post("/v1/jobs", status_code=202, responses=problems(402, 415), openapi_extra=_FORM, tags=["jobs"])
async def create_job(request: Request, t: Writer,
                     idempotency_key: Annotated[str, Header(max_length=64, pattern=r"^[\x21-\x7e]*$")] = ""):
    """Submit a brief. Planning starts at once and buys no video.

    Send an `Idempotency-Key` to make retries safe: the same key and content return the same job.
    """
    if int(request.headers["content-length"]) > t.plan.upload_mb * 1_000_000:
        raise HTTPException(413, f"the {t.plan.name} plan allows uploads up to {t.plan.upload_mb} MB")
    if not request.headers.get("content-type", "").startswith("multipart/form-data"):
        raise HTTPException(422, "send multipart/form-data with a 'brief' field")
    # Read here rather than in the signature, so a caller without a key can't make us store an upload.
    async with request.form(max_files=MAX_FILES, max_fields=5) as form:
        brief = _parse(form.get("brief"))
        files = [f for f in form.getlist("files") if not isinstance(f, str) and f.filename]
        _check_files(brief, files)
        digest = hashlib.sha256((brief.model_dump_json() + repr([(f.filename, f.size) for f in files]))
                                .encode()).hexdigest()
        with session() as s:
            if old := _replay(s, t, idempotency_key, digest):
                return old
            _quota(s, t, brief)  # cheap refusal before storing anything
        job = Job(id=new_id(), tenant_id=t.id, brief=brief.model_dump(mode="json"), files=[], outputs=[],
                  request_id=request.state.request_id, idem_key=idempotency_key or None, idem_hash=digest)
        try:
            for i, f in enumerate(files):
                # The client's filename is never used as a path.
                suffix = Path(f.filename or "").suffix.lower()
                k = storage_key(job.id, "in", f"upload{i}{suffix}")
                await asyncio.to_thread(storage().put, k, f.file)
                job.files = [*job.files, k]
            with session() as s:
                lock(s, int(t.id[:15], 16))
                _quota(s, t, brief)
                s.add(job)
                s.flush()
                audit.record(s, tenant=t.id, actor=t.actor, action="job.created", target=job.id,
                             source=brief.source_kind, rights_confirmed=brief.rights_confirmed,
                             request_id=job.request_id)
        except Exception as e:
            # Without a job row, retention would never find these files.
            with contextlib.suppress(Deferred):
                await asyncio.to_thread(storage().delete_job, job.id)
            if isinstance(e, IntegrityError):  # a twin request with the same key won the race
                with session() as s:
                    if old := _replay(s, t, idempotency_key, digest):
                        return old
            raise
    return {"id": job.id, "status": "queued"}


def _parse(raw) -> Brief:
    try:
        brief = Brief.model_validate_json(raw if isinstance(raw, str) else "")
        screen_brief(brief)
        return brief
    except ValidationError as e:
        raise HTTPException(422, [{"loc": [str(x) for x in d["loc"]], "msg": d["msg"]} for d in e.errors()]) from e
    except Blocked as e:
        raise HTTPException(422, str(e)) from e


def _check_files(brief: Brief, files: list) -> None:
    allowed = SUFFIXES.get(brief.source_kind, set())
    if any(Path(f.filename or "").suffix.lower() not in allowed for f in files):
        raise HTTPException(415, f"{brief.source_kind} accepts: {', '.join(sorted(allowed)) or 'no files'}")
    if brief.source_kind == "images" and not files:
        raise HTTPException(422, "upload at least one image")
    if brief.source_kind == "podcast" and not files and not brief.url:
        raise HTTPException(422, "upload an audio/video file or give a podcast URL")


def _replay(s, t, idem: str, digest: str) -> dict | None:
    old = s.scalar(select(Job).where(Job.tenant_id == t.id, Job.idem_key == idem)) if idem else None
    if old is None:
        return None
    if old.idem_hash != digest:
        raise HTTPException(422, "this Idempotency-Key was already used with different content")
    return {"id": old.id, "status": old.status}


@app.get("/v1/jobs", responses=problems(404), tags=["jobs"])
def list_jobs(t: Reader, limit: Annotated[int, Query(ge=1, le=100)] = 20,
              before: Annotated[str, Query(max_length=32, description="Job id; returns older jobs")] = ""):
    with session() as s:
        q = select(Job).where(Job.tenant_id == t.id)
        if before:
            q = q.where(Job.created_at < own(s, t, before).created_at)
        rows = s.scalars(q.order_by(Job.created_at.desc()).limit(limit)).all()
        return [{"id": j.id, "status": j.status, "brand": j.brief["brand"],
                 "source": j.brief["source_kind"], "created_at": j.created_at} for j in rows]


@app.get("/v1/jobs/{job_id}", responses=problems(404), tags=["jobs"])
def get_job(job_id: str, t: Reader):
    with session() as s:
        return view(s, own(s, t, job_id))


@app.delete("/v1/jobs/{job_id}", responses=problems(404, 409), tags=["jobs"])
def erase_job(job_id: str, t: Writer):
    """Permanently erase a job's media, scripts, AI transcript and reviewers' details.

    Cost and audit records remain; they contain no content.
    """
    with session() as s:
        job = own(s, t, job_id, lock_row=True)
        if job.status not in (*TERMINAL, "awaiting_approval"):
            raise HTTPException(409, f"job is {job.status}; wait for it to finish")
        if job.status == "awaiting_approval":  # first, so nobody can approve it halfway through
            job.status = "rejected"
    anyio.from_thread.run(functools.partial(erase, job_id, everything=True))
    with session() as s:
        audit.record(s, tenant=t.id, actor=t.actor, action="job.erased", target=job_id)
    return {"id": job_id, "erased": True}


class Approval(BaseModel):
    max_usd: float = Field(ge=0, le=100_000, allow_inf_nan=False,
                           description="The most you agree to spend; must cover the estimate")


@app.post("/v1/jobs/{job_id}/approve", responses=problems(402, 404, 409), tags=["jobs"])
def approve(job_id: str, body: Approval, t: Approver):
    """Agree to spend the estimate. Needs a key with the `approve` permission."""
    with session() as s:
        job = own(s, t, job_id, lock_row=True)
        if job.status != "awaiting_approval":
            raise HTTPException(409, f"job is {job.status}")
        estimate = (job.plan or {})["estimate_usd"]
        if body.max_usd + 1e-9 < estimate:
            raise HTTPException(422, f"estimate is ${estimate:.2f}; max_usd must cover it")
        try:
            budget.reserve(s, job, estimate)
        except budget.BudgetExceeded as e:
            telemetry.BLOCKED.labels("budget").inc()
            raise HTTPException(402, str(e)) from e
        job.status = "approved"
        audit.record(s, tenant=t.id, actor=t.actor, action="job.approved", target=job.id, usd=estimate)
        return {"id": job.id, "status": job.status, "approved_usd": estimate}


@app.post("/v1/jobs/{job_id}/reject", responses=problems(404, 409), tags=["jobs"])
def reject(job_id: str, t: Approver):
    """Turn down a plan, or stop a swarm that is still working."""
    with session() as s:
        job = own(s, t, job_id, lock_row=True)
        if job.status not in ("awaiting_approval", "swarming", "needs_review"):
            raise HTTPException(409, f"job is {job.status}")
        was, job.status = job.status, "rejected"
        audit.record(s, tenant=t.id, actor=t.actor, action="job.rejected", target=job.id, was=was)
    if was != "awaiting_approval":
        with contextlib.suppress(Deferred):  # the status above already stops the agents
            anyio.from_thread.run(swarm.cancel, job_id)
    return {"id": job_id, "status": "rejected"}


# ---------- swarm layers ----------

@app.get("/v1/jobs/{job_id}/layers", responses=problems(404), tags=["swarm"])
def layers(job_id: str, t: Reader):
    """Every layer of a swarm: quality score, time, parallel speed-up, cost, and each agent's work."""
    with session() as s:
        own(s, t, job_id)
        usd = {r["flow"]: r["usd"] for r in budget.breakdown(s, "flow", job_id=job_id)}
        runs = s.scalars(select(AgentRun).where(AgentRun.job_id == job_id).order_by(AgentRun.idx)).all()
        out = []
        for lr in s.scalars(select(LayerRun).where(LayerRun.job_id == job_id).order_by(LayerRun.started_at)):
            d = lr.detail
            speedup = round(d["agent_seconds"] / d["seconds"], 2) if d.get("seconds") else None
            out.append({"layer": lr.layer, "status": lr.status, "score": lr.score, **d, "speedup": speedup,
                        "usd": usd.get(f"swarm.{lr.layer}", 0.0), "runs": [
                            {"idx": r.idx, "status": r.status, "ms": r.ms, "attempts": r.attempts, "cached": r.cached,
                             "worker": r.worker, "error": r.error, "trace_id": r.trace_id, "output": r.output}
                            for r in runs if r.layer == lr.layer]})
        return {"job": job_id, "layers": out}


class LayerDecision(BaseModel):
    approve: bool
    drop: list[Annotated[int, Field(ge=0, le=100)]] = Field(
        default=[], max_length=20, description="idx of outputs to leave out of the next layer")


@app.post("/v1/jobs/{job_id}/layers/{layer}/decide", responses=problems(404, 409), tags=["swarm"])
def decide_layer(job_id: str, layer: str, body: LayerDecision, t: Approver):
    """Answer a paused layer: carry on (optionally without some outputs), or stop the job."""
    # Not async: this holds a row lock while it waits. On the event loop, a second request for the
    # same row would block the loop, and the first could then never finish.
    with session() as s:
        job = own(s, t, job_id, lock_row=True)
        lr = s.get(LayerRun, (job_id, layer), with_for_update=True) if layer in BY_NAME else None
        if job.status != "needs_review" or lr is None or lr.status != "needs_review":
            raise HTTPException(409, "this layer isn't waiting for a decision")
        live = s.scalars(select(AgentRun).where(AgentRun.job_id == job_id, AgentRun.layer == layer,
                                                AgentRun.status == "done")).all()
        if body.approve and not {r.idx for r in live} - set(body.drop):
            raise HTTPException(422, "keep at least one output, or reject the layer")
        # Inside the transaction: if the orchestrator can't be told, nothing here is saved either.
        anyio.from_thread.run(swarm.decide, job_id, layer, body.approve)
        if body.approve:
            for r in live:
                if r.idx in body.drop:
                    r.status = "dropped"
        lr.status = "done" if body.approve else "rejected"
        audit.record(s, tenant=t.id, actor=t.actor, action="layer.decided", target=job_id, layer=layer,
                     approved=body.approve, dropped=body.drop)
    return {"job": job_id, "layer": layer, "approved": body.approve}


# ---------- money, learning, audit ----------

@app.get("/v1/jobs/{job_id}/costs", responses=problems(404), tags=["costs"])
def job_costs(job_id: str, t: Reader):
    """Every cent of one job, by flow, with the quote beside what was really spent."""
    with session() as s:
        job = own(s, t, job_id)
        flows = budget.breakdown(s, "flow", job_id=job_id)
        total = round(sum(f["usd"] for f in flows), 6)
        video = round(sum(f["usd"] for f in flows if f["flow"].startswith("video.")), 6)
        quoted = (job.plan or {}).get("estimate_usd")
        done = sum("duration" in o for o in job.outputs or [])
        return {"job": job_id, "total_usd": total, "flows": flows,
                "video": {"quoted_usd": quoted, "approved_usd": job.approved_usd, "spent_usd": video},
                "usd_per_short": round(total / done, 6) if done else None}


@app.get("/v1/costs", tags=["costs"])
def costs(t: Reader, by: Annotated[str, Query(pattern="^(flow|kind|job|day)$")] = "flow"):
    """This month's spend, grouped."""
    with session() as s:
        rows = budget.breakdown(s, by, tenant_id=t.id, since=budget.month_start())
        return {"by": by, "total_usd": round(sum(r["usd"] for r in rows), 6), "rows": rows}


@app.get("/v1/usage", tags=["costs"])
def usage(t: Reader):
    """What you've used, and what your plan allows."""
    p = t.plan
    with session() as s:
        jobs = s.scalar(select(func.count()).select_from(Job).where(
            Job.tenant_id == t.id, Job.created_at >= budget.month_start(), Job.status != "failed"))
        return {"plan": p.name,
                "jobs_this_month": {"used": jobs, "limit": p.jobs_per_month},
                "spend_24h_usd": {"used": round(budget.spent(s, tenant_id=t.id, hours=24), 4), "limit": p.daily_usd},
                "spend_month_usd": {"used": round(budget.spent(s, tenant_id=t.id, since=budget.month_start()), 4),
                                    "limit": p.monthly_usd},
                "per_job": {"variants": p.variants, "seconds": p.seconds, "usd": p.job_usd,
                            "upload_mb": p.upload_mb, "watermark": p.watermark},
                "active_jobs": p.active_jobs, "requests_per_min": p.requests_per_min,
                "key_permissions": sorted(t.scopes)}


@app.get("/v1/insights", tags=["learning"])
def insights(t: Reader):
    """What people liked, by hook: the evidence for which angles to reuse, and the sales leads."""
    with session() as s:
        rows = s.execute(select(Rating, Job).join(Job).where(Job.tenant_id == t.id)
                         .order_by(Rating.created_at.desc()).limit(500)).all()
    by_hook: dict[str, list[int]] = {}
    for r, j in rows:
        if j.plan:
            by_hook.setdefault(j.plan["shorts"][r.output_idx]["hook"], []).append(r.score)
    return {
        "ratings": len(rows),
        "would_pay_rate": round(sum(r.would_pay for r, _ in rows) / len(rows), 2) if rows else None,
        "hooks": sorted(({"hook": h, "mean": round(sum(v) / len(v), 2), "n": len(v)}
                         for h, v in by_hook.items()), key=lambda x: -x["mean"]),
        "leads": [{"email": r.email, "score": r.score, "comment": r.comment, "job": j.id}
                  for r, j in rows if r.email and r.would_pay and "approve" in t.scopes],
    }


@app.get("/v1/audit", tags=["audit"], responses={200: {"content": {"application/x-ndjson": {}}}})
def audit_log(t: Reader, limit: Annotated[int, Query(ge=1, le=500)] = 50,
              before: Annotated[int, Query(ge=0, le=2**31 - 1, description="Sequence number; returns older events")] = 0,
              format: Annotated[str, Query(pattern="^(json|ndjson)$")] = "json"):
    """Your events, newest first. Workers verify the whole chain every five minutes and alert."""
    with session() as s:
        q = select(Audit).where(Audit.tenant_id == t.id)
        if before:
            q = q.where(Audit.seq < before)
        events = [{"seq": a.seq, "ts": a.ts, "actor": a.actor, "action": a.action, "target": a.target,
                   "detail": a.detail, "hash": a.hash}
                  for a in s.scalars(q.order_by(Audit.seq.desc()).limit(limit))]
    if format == "ndjson":  # for shipping to a SIEM
        return PlainTextResponse("".join(json.dumps(e) + "\n" for e in events), media_type="application/x-ndjson")
    return {"events": events}


# ---------- public review page (signed link, no account) ----------

def reviewable(s, job_id: str, exp: int, sig: str) -> Job:
    job = s.get(Job, job_id) if review_valid(job_id, exp, sig) else None
    if job is None or job.status not in ("done", "partial") or job.purged_at:
        raise HTTPException(403, "this link is invalid or has expired")
    return job


Exp = Annotated[int, Query(ge=0, le=2**53)]
Sig = Annotated[str, Query(max_length=64)]


@app.get("/r/{job_id}", response_class=HTMLResponse, include_in_schema=False)
def review(request: Request, job_id: str, exp: Exp, sig: Sig, thanks: int = -1):
    rate_limit_ip(request, "review", 120)
    with session() as s:
        job = reviewable(s, job_id, exp, sig)
    r = templates.TemplateResponse(request, "review.html", {
        "brand": job.brief["brand"], "outputs": [o for o in job.outputs if "key" in o],
        "q": f"exp={exp}&sig={sig}", "job_id": job_id, "thanks": thanks,
        "offer": settings().pilot_offer})
    r.headers["Content-Security-Policy"] = ("default-src 'none'; media-src 'self'; frame-ancestors 'none'; "
                                            "base-uri 'none'; style-src 'unsafe-inline'; form-action 'self'")
    return r


_RANGE = re.compile(r"^bytes=\d{0,12}-\d{0,12}$")


@app.get("/r/{job_id}/media/{idx}", include_in_schema=False)
def media(request: Request, job_id: str, idx: int, exp: Exp, sig: Sig,
          range_: Annotated[str, Header(alias="range")] = ""):
    rate_limit_ip(request, "media", 300)
    with session() as s:
        job = reviewable(s, job_id, exp, sig)
    out = next((o for o in job.outputs if o["idx"] == idx and "key" in o), None)
    if out is None or not storage().exists(out["key"]):
        raise HTTPException(404, "not found")
    try:
        path, obj = storage().open(out["key"], range_ if _RANGE.match(range_) else None)
    except ClientError as e:  # the viewer asked for bytes past the end
        raise HTTPException(416, "that part of the video doesn't exist") from e
    if path:
        return FileResponse(path, media_type="video/mp4")
    # Streamed through us, so the bucket never has to be public.
    h = {"Accept-Ranges": "bytes", "Content-Length": str(obj["ContentLength"])}
    if "ContentRange" in obj:
        h["Content-Range"] = obj["ContentRange"]
    return StreamingResponse(obj["Body"].iter_chunks(256 * 1024), 206 if "ContentRange" in obj else 200,
                             headers=h, media_type="video/mp4")


@app.post("/r/{job_id}/rate/{idx}", include_in_schema=False)
def rate(request: Request, job_id: str, idx: int, exp: Exp, sig: Sig, data: Annotated[RatingIn, Form()]):
    rate_limit_ip(request, "rate", 10)
    with session() as s:
        job = reviewable(s, job_id, exp, sig)
        if not any(o["idx"] == idx and "key" in o for o in job.outputs):
            raise HTTPException(404, "not found")
        n = s.scalar(select(func.count()).select_from(Rating).where(Rating.job_id == job_id))
        if (n or 0) >= MAX_RATINGS:
            raise HTTPException(429, "this link has collected its maximum number of ratings")
        s.add(Rating(job_id=job_id, output_idx=idx, **data.model_dump()))
        # No email in the audit log: it is append-only, so personal data there couldn't be erased.
        audit.record(s, tenant=job.tenant_id, actor="reviewer", action="rating.added", target=job_id,
                     score=data.score, would_pay=data.would_pay)
    telemetry.RATING.observe(data.score)
    return RedirectResponse(f"/r/{job_id}?exp={exp}&sig={sig}&thanks={idx}", 303)


# ---------- console and health ----------

@app.get("/", response_class=HTMLResponse, include_in_schema=False)
def console(request: Request):
    nonce = new_id()
    r = templates.TemplateResponse(request, "console.html", {"nonce": nonce, "mode": settings().mode})
    r.headers["Content-Security-Policy"] = (
        f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'unsafe-inline'; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    return r


@app.get("/healthz", tags=["health"])
def healthz():
    return {"ok": True, "mode": settings().mode}


@app.get("/readyz", tags=["health"])
def readyz():
    with session() as s:
        s.execute(text("SELECT 1"))
    return {"ok": True}


def main() -> None:
    import uvicorn
    telemetry.setup("api")
    bootstrap()
    # Uploads spool here rather than to a memory-backed /tmp.
    spool = settings().data_dir / "spool"
    spool.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(spool)
    start_http_server(settings().metrics_port)  # separate port: never exposed through the ingress
    # Trusted proxies come from FORWARDED_ALLOW_IPS; by default only localhost may set client IPs.
    uvicorn.run(app, host="0.0.0.0", port=8080, access_log=False, server_header=False,
                timeout_keep_alive=30, limit_concurrency=200)


__all__ = ["app", "bootstrap", "main"]

if __name__ == "__main__":
    main()
