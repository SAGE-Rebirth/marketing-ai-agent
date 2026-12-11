"""Tamper-evident audit log: each row's HMAC covers the previous row's HMAC.

Editing, reordering or removing a middle row breaks verification. Cutting rows off the end does
not, so every head hash is also written to the log stream, which lives outside this database.
"""
import hashlib
import hmac
import json

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import settings
from .db import Audit, lock, now

log = structlog.get_logger("audit")
GENESIS = "0" * 64


def _digest(prev: str, row: dict) -> str:
    body = prev + json.dumps(row, sort_keys=True, separators=(",", ":"), default=str)
    key = settings().audit_key.get_secret_value().encode()
    return hmac.new(key, body.encode(), hashlib.sha256).hexdigest()


def _row(a: Audit) -> dict:
    return {k: getattr(a, k) for k in ("ts", "tenant_id", "actor", "action", "target", "detail")}


def record(s: Session, *, tenant: str, actor: str, action: str, target: str, **detail) -> str:
    """Append inside the caller's transaction, so the action and its audit row commit together."""
    lock(s, 727002)
    s.flush()
    prev = s.scalar(select(Audit.hash).order_by(Audit.seq.desc()).limit(1)) or GENESIS
    detail = json.loads(json.dumps(detail, default=str))
    a = Audit(ts=now().isoformat(), tenant_id=tenant, actor=actor, action=action, target=target,
              detail=detail, prev_hash=prev, hash="")
    a.hash = _digest(prev, _row(a))
    s.add(a)
    s.flush()
    log.info("audit", action=action, target=target, actor=actor, seq=a.seq, head=a.hash)
    return a.hash


def verify(s: Session) -> tuple[bool, int]:
    """Returns (ok, rows_checked_or_first_bad_seq)."""
    prev, n = GENESIS, 0
    for a in s.scalars(select(Audit).order_by(Audit.seq)):
        if a.prev_hash != prev or not hmac.compare_digest(a.hash, _digest(prev, _row(a))):
            return False, a.seq
        prev, n = a.hash, n + 1
    return True, n
