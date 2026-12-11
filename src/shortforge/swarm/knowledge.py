"""What agents know together.

1. `once(...)`: a shared cache with single-flight. If ten agents on five machines need the same
   answer, one computes it and the rest wait for it. Saves money; survives crashes via a lease.
2. The findings board: facts any agent can publish and any later agent, or a later campaign for
   the same brand, can search.

Both are private to one customer. Board entries come from outside material, so they're screened
before storing and offered to agents as background, never as instructions or as fact.
"""
import asyncio
import hashlib
import json
import re
from collections.abc import Awaitable, Callable
from datetime import timedelta

import structlog
from sqlalchemy import delete, select
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import IntegrityError

from ..config import settings
from ..db import Knowledge, SharedCache, engine, new_id, now, session
from ..guardrails import injection_hits, redact
from ..telemetry import CACHE

log = structlog.get_logger("knowledge")
LEASE_S = 45
_WORD = re.compile(r"[^\W\d_]{3,}")  # letters of any alphabet
_STOP = {"the", "and", "for", "that", "this", "with", "you", "your", "are", "was", "were", "has", "have", "from", "they", "their", "our", "who", "how", "what"}


def cache_key(tenant_id: str, *parts) -> str:
    """The tenant is always part of the key, so customers can't share an entry even by accident."""
    c = settings()  # a mock answer must never be served in live mode, nor an old model's after a change
    return hashlib.sha256(json.dumps([tenant_id, c.mode, c.llm_model, *parts], sort_keys=True).encode()).hexdigest()


async def once(key: str, tenant_id: str, job_id: str, compute: Callable[[], Awaitable[dict]],
               poll: float = 0.25, good: Callable[[dict], bool] = lambda v: True) -> tuple[dict, bool]:
    """Returns (value, came_from_cache). An answer that isn't `good` is returned but not kept, so one
    bad reply can't be served again for a month."""
    me = new_id()
    while True:
        value, mine = _claim(key, tenant_id, job_id, me)
        if value is not None:
            CACHE.labels("hit").inc()
            return value, True
        if mine:
            break
        await asyncio.sleep(poll)
    CACHE.labels("miss").inc()
    keeper = asyncio.create_task(_renew(key, me))
    try:
        value = await compute()
    except BaseException:
        _release(key, me)
        raise
    finally:
        keeper.cancel()
    if not good(value):
        _release(key, me)
        return value, False
    with session() as s:
        row = s.get(SharedCache, key, with_for_update=True)
        if row and row.holder == me:
            row.value, row.holder = value, None
            row.expires_at = now() + timedelta(days=settings().knowledge_days)
    return value, False


def _release(key: str, me: str) -> None:
    """Let someone else try at once."""
    with session() as s:
        s.execute(delete(SharedCache).where(SharedCache.key == key, SharedCache.holder == me))


def _claim(key: str, tenant_id: str, job_id: str, me: str) -> tuple[dict | None, bool]:
    lease = now() + timedelta(seconds=LEASE_S)
    try:
        with session() as s:
            row = s.get(SharedCache, key, with_for_update=True)
            if row and row.value is not None and row.expires_at > now():
                row.hits += 1
                return row.value, False
            if row and row.value is None and row.lease_until and row.lease_until > now():
                return None, False
            if row is None:
                row = SharedCache(key=key, tenant_id=tenant_id, hits=0)
                s.add(row)
            row.job_id, row.value, row.holder, row.lease_until, row.expires_at = job_id, None, me, lease, lease
            return None, True
    except IntegrityError:  # someone inserted it first
        return None, False


async def _renew(key: str, me: str) -> None:
    while True:
        await asyncio.sleep(LEASE_S / 3)
        try:
            with session() as s:
                row = s.get(SharedCache, key, with_for_update=True)
                if row and row.holder == me:
                    row.lease_until = now() + timedelta(seconds=LEASE_S)
        except Exception:  # try again next time; the lease lasts three tries
            log.exception("lease_renew_error")


# ---------- findings board ----------

def publish(tenant_id: str, brand: str, job_id: str, kind: str, claim: str, quote: str) -> bool:
    if injection_hits(f"{claim} {quote}"):
        CACHE.labels("finding_refused").inc()
        return False  # one poisoned page must not reach every future campaign
    claim, quote = redact(claim)[0], redact(quote)[0]
    fid = cache_key(tenant_id, brand.lower(), " ".join(sorted(_words(claim))) or claim)
    until = now() + timedelta(days=settings().knowledge_days)
    ins = (postgresql if engine().dialect.name == "postgresql" else sqlite).insert(Knowledge)
    with session() as s:  # finding it again keeps it alive
        s.execute(ins.values(id=fid, tenant_id=tenant_id, brand=brand.lower(), kind=kind, claim=claim, quote=quote,
                             job_id=job_id, uses=0, created_at=now(), expires_at=until)
                  .on_conflict_do_update(index_elements=["id"], set_={"expires_at": until}))
    CACHE.labels("finding_published").inc()
    return True


def search(tenant_id: str, brand: str, query: str, *, limit: int = 6, exclude_job: str = "") -> list[Knowledge]:
    """Best matches by shared words, rare words counting more.

    A brand has at most a few hundred live findings, so scoring them here is instant and needs no
    vector database or paid embedding calls. Past a few thousand, switch to pgvector.
    """
    with session() as s:
        rows = list(s.scalars(select(Knowledge).where(
            Knowledge.tenant_id == tenant_id, Knowledge.brand == brand.lower(), Knowledge.expires_at > now(),
            Knowledge.job_id != exclude_job).order_by(Knowledge.created_at.desc()).limit(500)))
    if not rows:
        return []
    bags = [_words(r.claim + " " + r.quote) for r in rows]
    freq: dict[str, int] = {}
    for bag in bags:
        for w in bag:
            freq[w] = freq.get(w, 0) + 1
    want = _words(query)
    ranked = sorted(zip((sum(1 / freq[w] for w in bag & want) for bag in bags), rows, strict=True),
                    key=lambda x: -x[0])
    best = [r for score, r in ranked[:limit] if score > 0]
    with session() as s:
        for r in best:
            if row := s.get(Knowledge, r.id):
                row.uses += 1
    return best


def _words(t: str) -> set[str]:
    return {w for w in _WORD.findall(t.lower()) if w not in _STOP}


def forget(s, job_id: str) -> None:
    s.execute(delete(Knowledge).where(Knowledge.job_id == job_id))
    s.execute(delete(SharedCache).where(SharedCache.job_id == job_id))


def prune(s) -> None:
    s.execute(delete(Knowledge).where(Knowledge.expires_at < now()))
    s.execute(delete(SharedCache).where(SharedCache.expires_at < now() - timedelta(minutes=10)))
