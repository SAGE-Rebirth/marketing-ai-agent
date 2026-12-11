"""Cross-process coordination, all in Postgres: rate limits, shared concurrency, circuit breaker,
kill switch. No Redis: at this scale (hundreds of requests a minute) one datastore is simpler to
run, back up and reason about."""
import asyncio
import contextlib
import time
from contextlib import asynccontextmanager
from datetime import timedelta

import structlog
from sqlalchemy import delete, func, select
from sqlalchemy.dialects import postgresql, sqlite

from .db import Breaker, Flag, RateWindow, Slot, engine, lock, new_id, now, session
from .telemetry import BREAKER, SLOTS

log = structlog.get_logger("coordination")


class Deferred(Exception):
    """Not a failure: put the job back and try again in `seconds`."""
    def __init__(self, reason: str, seconds: int = 60):
        self.seconds = seconds
        super().__init__(reason)


def hit(key: str, limit: int, window_s: int = 60) -> tuple[bool, int, int]:
    """Count one request. Returns (allowed, remaining, seconds until reset). Shared by all replicas."""
    t = int(time.time())
    win = t // window_s
    ins = (postgresql if engine().dialect.name == "postgresql" else sqlite).insert(RateWindow)
    with session() as s:
        n = s.scalar(ins.values(key=key, window=win, hits=1).on_conflict_do_update(
            index_elements=["key", "window"], set_={"hits": RateWindow.hits + 1}
        ).returning(RateWindow.hits))
    return n <= limit, max(0, limit - n), window_s - t % window_s


@asynccontextmanager
async def slot(name: str, capacity: int, ttl: int = 60, poll: float = 1.0):
    """Cluster-wide semaphore. A crashed holder's slot frees itself after `ttl`."""
    sid = new_id()
    while True:
        with session() as s:
            lock(s, 727004)
            s.execute(delete(Slot).where(Slot.until < now()))
            used = s.scalar(select(func.count()).select_from(Slot).where(Slot.name == name)) or 0
            if used < capacity:
                s.add(Slot(id=sid, name=name, until=now() + timedelta(seconds=ttl)))
                SLOTS.labels(name).set(used + 1)
                break
        await asyncio.sleep(poll)

    async def renew():
        while True:
            await asyncio.sleep(ttl / 3)
            try:
                with session() as s:
                    row = s.get(Slot, sid)
                    if row:
                        row.until = now() + timedelta(seconds=ttl)
            except Exception:  # try again next time; the slot lasts three tries
                log.exception("slot_renew_error")
    keeper = asyncio.create_task(renew())
    try:
        yield
    finally:
        keeper.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await keeper
        with session() as s:
            s.execute(delete(Slot).where(Slot.id == sid))


# --- circuit breaker: stop hammering, and stop burning job retries on, a provider that is down ---
TRIP_AFTER, OPEN_FOR = 5, 60


def breaker_check(name: str) -> None:
    with session() as s:
        b = s.get(Breaker, name)
        left = (b.open_until - now()).total_seconds() if b and b.open_until else 0
    BREAKER.labels(name).set(left > 0)
    if left > 0:
        raise Deferred(f"{name} is unavailable", int(left) + 1)


def breaker_record(name: str, ok: bool) -> None:
    with session() as s:
        b = s.get(Breaker, name, with_for_update=True)
        if b is None:
            if ok:
                return
            b = s.merge(Breaker(name=name, failures=0))
        if ok:
            b.failures, b.open_until = 0, None
        else:
            b.failures += 1
            if b.failures >= TRIP_AFTER:
                # Once expired, one more failure reopens it; one success closes it.
                b.open_until = now() + timedelta(seconds=OPEN_FOR)
                log.error("breaker_open", name=name, failures=b.failures)


# --- operator switches ---
def flag(s, name: str) -> str | None:
    f = s.get(Flag, name)
    return f.value if f else None


def set_flag(s, name: str, value: str | None) -> None:
    f = s.get(Flag, name)
    if value is None:
        if f:
            s.delete(f)
    elif f:
        f.value = value
    else:
        s.add(Flag(name=name, value=value))
