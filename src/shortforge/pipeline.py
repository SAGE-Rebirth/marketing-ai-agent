"""Job stages around the agent graph. Every step is safe to run twice, on any node."""
import asyncio
import json
import os
import shutil
import socket
import time
import uuid
from datetime import timedelta
from pathlib import Path

import structlog
from sqlalchemy import func, select

from . import audit, budget
from .agents.workflow import create_plan
from .config import settings
from .coordination import Deferred, slot
from .db import Job, Rating, Shot, new_id, now, session
from .guardrails import Blocked, injection_hits, redact, screen_brief
from .higgsfield import GenerationFailed, ProviderError, VideoProvider, build_request
from .media.ffmpeg import MediaError
from .media.ingest import ingest
from .media.render import Caption, Clip, chunk, render
from .schemas import Beat, Brief, Plan, Short, ShotEstimate, Source
from .storage import key as storage_key
from .storage import put_file, storage
from .telemetry import BLOCKED, GUARD, TOOL_CALLS

log = structlog.get_logger("pipeline")
HOOK_S, CTA_S = 3.0, 2.5
SOFTEN = "Family-friendly, brand-safe commercial footage. "


class LeaseLost(Exception):
    """Another worker owns this job now; stop without writing."""


class _Unconfirmed(Exception):
    """We gave up waiting for a shot that may still be charged."""


def scratch(job_id: str) -> Path:
    """Private to this process, so a stalled worker and its successor can't share files."""
    return settings().data_dir / "work" / f"{socket.gethostname()}-{os.getpid()}" / job_id


def clean(job_id: str) -> None:
    shutil.rmtree(scratch(job_id), ignore_errors=True)


def save(job: Job, **fields) -> None:
    """Write only while we still hold the lease, so a stalled worker can't overwrite its successor."""
    with session() as s:
        row = s.get_one(Job, job.id, with_for_update=True)
        if row.lease_token != job.lease_token:
            raise LeaseLost(job.id)
        for k, v in fields.items():
            setattr(row, k, v)
            setattr(job, k, v)


def shot_key(job_id: str, beat: Beat, attempt: int = 0) -> str:
    """Derived from content: identical shots across variants share a key, so they're bought once."""
    endpoint, payload = build_request(beat.visual, beat.prompt, beat.seconds)
    ident = json.dumps([job_id, endpoint, payload,
                        beat.image_index if beat.visual == "image" else None, attempt])
    return str(uuid.uuid5(uuid.NAMESPACE_URL, ident))


# ---------- stage 1: plan ----------

async def plan_job(job: Job, provider: VideoProvider) -> None:
    brief = Brief.model_validate(job.brief)
    if brief.mode == "swarm":
        return await _launch_swarm(job, brief)
    source, warnings = await read_source(job)
    plan = await create_plan(brief, source, job, liked_hooks=liked_hooks(job.tenant_id, brief.brand))
    plan.warnings = warnings + plan.warnings
    plan = await price_plan(job, plan, source, provider)
    await share_source(job, source)
    with session() as s:
        row = s.get_one(Job, job.id, with_for_update=True)
        if row.lease_token != job.lease_token:
            raise LeaseLost(job.id)
        row.source, row.plan, row.status = source.model_dump(), plan.model_dump(), "awaiting_approval"
        row.error = None  # from an earlier attempt
        job.status = row.status
        audit_plan(s, row, plan)


async def _launch_swarm(job: Job, brief: Brief) -> None:
    from .swarm import client
    with session() as s:
        agents = budget.plan_of(s, job.tenant_id).agents
    if not agents:  # moved to a smaller plan since submitting
        raise Blocked("agent swarms aren't part of your plan")
    # If we crash after this, our lease expires and another planner starts it again, harmlessly.
    await client.start(job.id, agents, list(brief.pause_after))
    with session() as s:
        row = s.get_one(Job, job.id, with_for_update=True)
        if row.status == "planning":  # the swarm may already have moved it on
            row.status = "swarming"
        job.status = row.status


async def read_source(job: Job) -> tuple[Source, list[str]]:
    """Fetch, transcribe and screen the input. Returns it with any warnings for the approver."""
    brief = Brief.model_validate(job.brief)
    screen_brief(brief)
    started, work = time.monotonic(), scratch(job.id) / "in"
    local = [str(await asyncio.to_thread(storage().get, k, work / Path(k).name)) for k in job.files]
    source = await ingest(brief, local, work)
    with session() as s:
        budget.book_compute(s, job, "plan.ingest", time.monotonic() - started, new_id())
    return source, _guard_source(job, source)


async def price_plan(job: Job, plan: Plan, source: Source, provider: VideoProvider) -> Plan:
    plan.shots = await _estimate(job.id, plan.shorts, source, provider)
    plan.estimate_usd, plan.priced_for = round(sum(x.usd for x in plan.shots), 4), _tariff()
    return plan


def _tariff() -> str:
    return f"{settings().video_model}@{settings().video_resolution}"


async def share_source(job: Job, source: Source) -> None:
    """Another machine may continue this job, so hand the media over through shared storage."""
    if source.media_path:
        source.media_path = await _share(job.id, source.media_path)
    source.image_paths = [await _share(job.id, p) for p in source.image_paths]


def audit_plan(s, job: Job, plan: Plan) -> None:
    audit.record(s, tenant=job.tenant_id, actor="agent", action="plan.created", target=job.id,
                 estimate_usd=plan.estimate_usd, passed=plan.passed, revisions=plan.revisions,
                 warnings=len(plan.warnings))


def _guard_source(job: Job, source: Source) -> list[str]:
    """Mask personal data before any model sees it; detect text aimed at the model."""
    b = job.brief
    hits = injection_hits(source.text) + injection_hits(f"{b['brand']} {b['audience']} {b.get('goal', '')} {b.get('tone', '')}")
    source.text, found = redact(source.text)
    for seg in source.segments:
        seg.text, _ = redact(seg.text)
    warnings = []
    for kind, n in found.items():
        GUARD.labels(kind.replace(" ", "_")).inc(n)
    if found:
        warnings.append("masked before AI use: " + ", ".join(f"{n} {k}" for k, n in found.items()))
    if hits:
        GUARD.labels("injection").inc()
        warnings.append("the source contains text that looks like instructions to an AI; read the scripts closely")
    if found or hits:
        with session() as s:
            audit.record(s, tenant=job.tenant_id, actor="guardrail", action="source.flagged", target=job.id,
                         masked=found, injection_hits=hits)
    if hits and settings().injection_action == "block":
        BLOCKED.labels("injection").inc()
        raise Blocked("the source contains instructions aimed at an AI")
    return warnings


def liked_hooks(tenant_id: str, brand: str) -> tuple[str, ...]:
    """Per brand: an agency's clients must not learn from each other."""
    with session() as s:
        rows = s.execute(select(Job.plan, Rating.output_idx).join(Rating, Rating.job_id == Job.id)
                         .where(Job.tenant_id == tenant_id, Rating.score >= 4,
                                func.lower(Job.brief["brand"].as_string()) == brand.lower())
                         .order_by(Rating.score.desc(), Rating.created_at.desc()).limit(3)).all()
    return tuple(dict.fromkeys(p["shorts"][i]["hook"] for p, i in rows if p))


async def _share(job_id: str, path: str) -> str:
    return await asyncio.to_thread(put_file, storage_key(job_id, "in", Path(path).name), Path(path))


async def localise(job_id: str, source: Source) -> Source:
    """Bring shared media onto this node."""
    async def fetch(k: str) -> str:
        dest = scratch(job_id) / "in" / Path(k).name
        if not dest.exists():
            await asyncio.to_thread(storage().get, k, dest)
        return str(dest)
    out = source.model_copy()
    if source.media_path:
        out.media_path = await fetch(source.media_path)
    out.image_paths = [await fetch(k) for k in source.image_paths]
    return out


async def _estimate(job_id: str, shorts: list[Short], source: Source, provider) -> list[ShotEstimate]:
    uploaded: dict[int, str] = {}
    todo: dict[str, tuple[int, int, Beat]] = {}
    for si, sh in enumerate(shorts):
        for bi, b in enumerate(sh.beats):
            if b.visual != "clip":
                todo.setdefault(shot_key(job_id, b), (si, bi, b))

    async def one(si: int, bi: int, b: Beat) -> ShotEstimate:
        if b.visual == "image" and b.image_index not in uploaded:
            uploaded[b.image_index] = await provider.upload(Path(source.image_paths[b.image_index]))
        endpoint, payload = build_request(b.visual, b.prompt, b.seconds, uploaded.get(b.image_index, ""))
        return ShotEstimate(short_idx=si, beat_idx=bi, visual=b.visual,
                            usd=await provider.estimate(endpoint, payload))
    return [await one(*t) for t in todo.values()]


# ---------- stage 2: render (only after approval) ----------

async def render_job(job: Job, provider: VideoProvider) -> None:
    if job.approved_at is None:
        raise PermissionError("render attempted without approval")
    plan = Plan.model_validate(job.plan)
    if plan.priced_for and plan.priced_for != _tariff():
        raise PermissionError("video prices changed after this was approved; please submit it again")
    source = await localise(job.id, Source.model_validate(job.source))
    with session() as s:
        watermark = budget.plan_of(s, job.tenant_id).watermark
    shots = await _buy_shots(job, plan, source, provider)
    outputs, degraded = [], False
    for i, sh in enumerate(plan.shorts):
        out = scratch(job.id) / "out" / f"{i}.mp4"
        missing = sum(1 for b in sh.beats if b.visual != "clip" and not shots.get(shot_key(job.id, b)))
        entry = {"idx": i, "title": sh.title, "hook": sh.hook, "post_caption": sh.post_caption,
                 "hashtags": sh.hashtags, "fallback_shots": missing}
        started = time.monotonic()
        try:
            qa = await render(_clips(job.id, sh, source, shots, watermark), out, scratch(job.id) / f"seg{i}")
            k = await asyncio.to_thread(put_file, storage_key(job.id, "out", f"{i}.mp4"), out)
            entry |= {"key": k, "duration": round(qa["duration"], 2)}
        except MediaError as e:
            log.error("render_failed", job=job.id, short=i, error=str(e))
            entry["error"] = "render failed"
        with session() as s:
            budget.book_compute(s, job, "render.compute", time.monotonic() - started, new_id())
        degraded |= missing > 0 or "error" in entry
        outputs.append(entry)
    good = [o for o in outputs if "key" in o]
    status = "failed" if not good else "partial" if degraded else "done"
    save(job, outputs=outputs, status=status, error=None if good else "no short could be rendered")
    with session() as s:
        audit.record(s, tenant=job.tenant_id, actor="worker", action="job.rendered", target=job.id,
                     status=status, outputs=len(good), quoted_usd=job.approved_usd,
                     spent_usd=round(budget.spent(s, job_id=job.id), 6))


async def _buy_shots(job: Job, plan: Plan, source: Source, provider) -> dict[str, str | None]:
    """{shot key: local path, or None if it had to be replaced by a fallback card}"""
    beats = {shot_key(job.id, b): b for sh in plan.shorts for b in sh.beats if b.visual != "clip"}
    quotes = {shot_key(job.id, plan.shorts[e.short_idx].beats[e.beat_idx]): e.usd for e in plan.shots}
    sem = asyncio.Semaphore(settings().video_concurrency)
    in_flight: dict[str, float] = {}

    async def one(key: str, beat: Beat) -> tuple[str, str | None]:
        async with sem:
            for attempt in range(2):
                b = beat if attempt == 0 else beat.model_copy(update={"prompt": SOFTEN + beat.prompt})
                k = key if attempt == 0 else shot_key(job.id, b, 1)
                try:
                    return key, await _buy(job, k, b, quotes[key], source, provider, in_flight)
                except GenerationFailed as e:
                    # Not charged. Moderation refusals get one softened retry.
                    log.warning("shot_failed", job=job.id, shot=k, status=e.status)
                except _Unconfirmed:
                    break
            return key, None

    tasks = [asyncio.create_task(one(k, b)) for k, b in beats.items()]
    try:
        return dict(await asyncio.gather(*tasks))
    except BaseException:
        for t in tasks:  # don't keep buying after a fatal error
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _buy(job: Job, key: str, beat: Beat, usd: float, source: Source, provider,
               in_flight: dict[str, float]) -> str:
    dest = scratch(job.id) / "shots" / f"{key}.mp4"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with session() as s:
        shot = s.get(Shot, key)
    if shot and shot.status == "done" and shot.path:
        if not dest.exists():
            await asyncio.to_thread(storage().get, shot.path, dest)
        return str(dest)
    if shot and shot.status in ("failed", "nsfw", "canceled"):
        raise GenerationFailed(shot.status)
    if shot and shot.status == "unconfirmed":
        raise _Unconfirmed
    if shot is None:
        image_url = ""
        if beat.visual == "image":
            image_url = await provider.upload(Path(source.image_paths[beat.image_index]))
        endpoint, payload = build_request(beat.visual, beat.prompt, beat.seconds, image_url)
        with session() as s:  # nothing awaits between the check and the reservation
            try:
                budget.check_shot(s, job, usd, sum(in_flight.values()))
            except budget.BudgetExceeded:
                BLOCKED.labels("job_budget").inc()
                raise
            shot = Shot(key=key, job_id=job.id, endpoint=endpoint, payload=payload, usd=usd)
            s.add(shot)
            audit.record(s, tenant=job.tenant_id, actor="worker", action="shot.submit", target=key,
                         job=job.id, endpoint=endpoint, usd=usd)
    in_flight[key] = usd
    try:
        # Shared by every worker: our Higgsfield account has one concurrency limit, not one per pod.
        async with slot("higgsfield", settings().video_concurrency):
            rid = shot.request_id
            if not rid:
                rid = await provider.submit(shot.endpoint, shot.payload, key)
                _shot(key, request_id=rid, status="submitted")
            try:
                url = await provider.wait(rid)
            except GenerationFailed as e:
                _shot(key, status=e.status)
                TOOL_CALLS.labels("higgsfield.generate", e.status).inc()
                raise
            except TimeoutError as e:
                if now() - shot.created_at < timedelta(hours=settings().shot_give_up_h):
                    raise Deferred("a video is still generating", 120) from e
                # Higgsfield may still finish it and charge us, so record the cost rather than hide it.
                _shot(key, status="unconfirmed")
                with session() as s:
                    budget.book(s, job, "video", key, usd, flow="video.unconfirmed")
                log.error("shot_unconfirmed", job=job.id, shot=key, usd=usd)
                raise _Unconfirmed from e
        # Generated means charged: book before downloading so a failed download can't hide the cost.
        with session() as s:
            budget.book(s, job, "video", key, usd, flow="video.generate", endpoint=shot.endpoint)
    finally:
        in_flight.pop(key, None)
    await provider.download(url, dest)  # Higgsfield deletes outputs after its retention window
    k = await asyncio.to_thread(put_file, storage_key(job.id, "shots", dest.name), dest)
    _shot(key, status="done", path=k)
    TOOL_CALLS.labels("higgsfield.generate", "ok").inc()
    return str(dest)


def _shot(key: str, **fields) -> None:
    with session() as s:
        row = s.get_one(Shot, key)
        for k, v in fields.items():
            setattr(row, k, v)


def _clips(job_id: str, sh: Short, source: Source, shots: dict, watermark: bool = False) -> list[Clip]:
    clips = []
    for i, b in enumerate(sh.beats):
        first, last = i == 0, i == len(sh.beats) - 1
        if b.visual == "clip":
            # Real speech on screen: caption what is actually said, not the model's paraphrase.
            caps = [c for g in source.segments if g.end > b.clip_start and g.start < b.clip_start + b.seconds
                    for c in chunk(g.text, g.start - b.clip_start, g.end - b.clip_start)]
            caps = [Caption(max(0, c.start), min(b.seconds, c.end), c.text) for c in caps
                    if c.end > 0 and c.start < b.seconds]
            clip = Clip(b.seconds, caps, source.media_path, b.clip_start)
        else:
            clip = Clip(b.seconds, chunk(b.caption, 0, b.seconds), shots.get(shot_key(job_id, b)))
        if first:
            clip.captions.append(Caption(0, min(HOOK_S, b.seconds), sh.hook, "hook"))
        if last:
            clip.captions.append(Caption(max(0, b.seconds - CTA_S), b.seconds, sh.cta, "cta"))
        if watermark:
            clip.captions.append(Caption(0, b.seconds, "Made with ShortForge", "mark"))
        clips.append(clip)
    return clips


__all__ = ["LeaseLost", "ProviderError", "plan_job", "render_job", "save"]
