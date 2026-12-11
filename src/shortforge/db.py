"""Postgres is the only stateful service: job queue, cost ledger, audit log, ratings.

SQLite works for unit tests; SKIP LOCKED and advisory locks apply on Postgres only.
"""
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from datetime import timezone as tz
from functools import lru_cache
from pathlib import Path
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    create_engine,
    text,
)
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column, sessionmaker
from sqlalchemy.types import TypeDecorator

from .config import settings


def now() -> datetime:
    return datetime.now(tz.utc)


def new_id() -> str:
    return uuid.uuid4().hex


class UTC(TypeDecorator):
    """Timezone-aware everywhere, including SQLite which drops tzinfo."""
    impl = DateTime(timezone=True)
    cache_ok = True

    def process_result_value(self, value, dialect):
        return value.replace(tzinfo=tz.utc) if value and value.tzinfo is None else value


# Exact in the database, plain floats in Python.
MONEY = Numeric(14, 6, asdecimal=False)


class Base(DeclarativeBase):
    pass


class Tenant(Base):
    __tablename__ = "tenants"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    plan: Mapped[str] = mapped_column(String(20), default="free")
    status: Mapped[str] = mapped_column(String(12), default="active")  # active | suspended
    created_at: Mapped[datetime] = mapped_column(UTC, default=now)


SCOPES = ("read", "write", "approve")


class ApiKey(Base):
    __tablename__ = "api_keys"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    name: Mapped[str] = mapped_column(String(80))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    scopes: Mapped[list] = mapped_column(JSON)
    expires_at: Mapped[datetime | None] = mapped_column(UTC)
    revoked_at: Mapped[datetime | None] = mapped_column(UTC)
    created_at: Mapped[datetime] = mapped_column(UTC, default=now)


# queued -> planning -> awaiting_approval -> approved -> rendering -> done | partial
# any -> failed; awaiting_approval -> rejected
class Job(Base):
    __tablename__ = "jobs"
    __table_args__ = (UniqueConstraint("tenant_id", "idem_key", name="uq_jobs_tenant_idem"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    tenant_id: Mapped[str] = mapped_column(ForeignKey("tenants.id"), index=True)
    status: Mapped[str] = mapped_column(String(20), default="queued", index=True)
    brief: Mapped[dict] = mapped_column(JSON)
    files: Mapped[list] = mapped_column(JSON, default=list)
    source: Mapped[dict | None] = mapped_column(JSON)
    plan: Mapped[dict | None] = mapped_column(JSON)
    outputs: Mapped[list] = mapped_column(JSON, default=list)
    approved_usd: Mapped[float] = mapped_column(MONEY, default=0.0)
    approved_at: Mapped[datetime | None] = mapped_column(UTC)
    error: Mapped[str | None] = mapped_column(Text)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    request_id: Mapped[str | None] = mapped_column(String(40))  # ties API logs to worker logs
    idem_key: Mapped[str | None] = mapped_column(String(64))
    idem_hash: Mapped[str | None] = mapped_column(String(64))
    not_before: Mapped[datetime | None] = mapped_column(UTC)
    purged_at: Mapped[datetime | None] = mapped_column(UTC)
    lease_token: Mapped[str | None] = mapped_column(String(32))
    lease_until: Mapped[datetime | None] = mapped_column(UTC)
    created_at: Mapped[datetime] = mapped_column(UTC, default=now)
    updated_at: Mapped[datetime] = mapped_column(UTC, default=now, onupdate=now)


class Shot(Base):
    """One paid generation. The payload is stored before submission so a resumed worker
    re-sends the identical body with the identical idempotency key."""
    __tablename__ = "shots"
    key: Mapped[str] = mapped_column(String(36), primary_key=True)  # idempotency key
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id"), index=True)
    endpoint: Mapped[str] = mapped_column(String(200))
    payload: Mapped[dict] = mapped_column(JSON)
    usd: Mapped[float] = mapped_column(MONEY)
    status: Mapped[str] = mapped_column(String(20), default="pending")
    request_id: Mapped[str | None] = mapped_column(String(64))
    path: Mapped[str | None] = mapped_column(String(500))
    created_at: Mapped[datetime] = mapped_column(UTC, default=now)


class Cost(Base):
    __tablename__ = "costs"
    __table_args__ = (UniqueConstraint("kind", "ref"),)  # a cost can never be booked twice
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    tenant_id: Mapped[str] = mapped_column(String(32), index=True)
    job_id: Mapped[str] = mapped_column(String(32), index=True)
    kind: Mapped[str] = mapped_column(String(10))  # llm | video | compute
    flow: Mapped[str] = mapped_column(String(30), default="unknown")  # e.g. plan.writer
    ref: Mapped[str] = mapped_column(String(64))
    usd: Mapped[float] = mapped_column(MONEY)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(UTC, default=now, index=True)


class Audit(Base):
    __tablename__ = "audit"
    seq: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[str] = mapped_column(String(40))
    tenant_id: Mapped[str] = mapped_column(String(32), index=True)
    actor: Mapped[str] = mapped_column(String(80))
    action: Mapped[str] = mapped_column(String(60))
    target: Mapped[str] = mapped_column(String(80))
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    prev_hash: Mapped[str] = mapped_column(String(64))
    hash: Mapped[str] = mapped_column(String(64))


class Rating(Base):
    __tablename__ = "ratings"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id"), index=True)
    output_idx: Mapped[int] = mapped_column(Integer)
    score: Mapped[int] = mapped_column(Integer)
    would_pay: Mapped[bool] = mapped_column(Boolean)
    comment: Mapped[str] = mapped_column(Text, default="")
    email: Mapped[str] = mapped_column(String(200), default="")
    created_at: Mapped[datetime] = mapped_column(UTC, default=now)


class RateWindow(Base):
    __tablename__ = "rate_windows"
    key: Mapped[str] = mapped_column(String(80), primary_key=True)
    window: Mapped[int] = mapped_column(Integer, primary_key=True)
    hits: Mapped[int] = mapped_column(Integer)


class Slot(Base):
    __tablename__ = "slots"
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=new_id)
    name: Mapped[str] = mapped_column(String(40), index=True)
    until: Mapped[datetime] = mapped_column(UTC)


class Breaker(Base):
    __tablename__ = "breakers"
    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    failures: Mapped[int] = mapped_column(Integer)
    open_until: Mapped[datetime | None] = mapped_column(UTC)


class Flag(Base):
    __tablename__ = "flags"
    name: Mapped[str] = mapped_column(String(40), primary_key=True)
    value: Mapped[str] = mapped_column(String(200))


class LayerRun(Base):
    """One swarm layer of one job: its outcome, score and timing."""
    __tablename__ = "layer_runs"
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id"), primary_key=True)
    layer: Mapped[str] = mapped_column(String(20), primary_key=True)
    status: Mapped[str] = mapped_column(String(20))  # running | done | needs_review | failed
    score: Mapped[float | None] = mapped_column(Float)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime] = mapped_column(UTC, default=now)
    finished_at: Mapped[datetime | None] = mapped_column(UTC)


class AgentRun(Base):
    """One agent's task. Also what makes agents safe to retry: a finished run is never repeated."""
    __tablename__ = "agent_runs"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)  # job:layer:index
    job_id: Mapped[str] = mapped_column(ForeignKey("jobs.id"), index=True)
    layer: Mapped[str] = mapped_column(String(20))
    idx: Mapped[int] = mapped_column(Integer)
    agent: Mapped[str] = mapped_column(String(40))
    status: Mapped[str] = mapped_column(String(12))  # running | done | failed | dropped
    attempts: Mapped[int] = mapped_column(Integer)
    cached: Mapped[bool] = mapped_column(Boolean)
    ms: Mapped[int] = mapped_column(Integer)
    worker: Mapped[str] = mapped_column(String(80))
    output: Mapped[Any] = mapped_column(JSON(none_as_null=True), nullable=True)
    error: Mapped[str | None] = mapped_column(String(200))
    trace_id: Mapped[str | None] = mapped_column(String(32))
    updated_at: Mapped[datetime] = mapped_column(UTC, default=now, onupdate=now)


class Knowledge(Base):
    __tablename__ = "knowledge"
    __table_args__ = (Index("ix_knowledge_tenant_brand", "tenant_id", "brand"),)
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32))
    brand: Mapped[str] = mapped_column(String(80))
    kind: Mapped[str] = mapped_column(String(30))
    claim: Mapped[str] = mapped_column(Text)
    quote: Mapped[str] = mapped_column(Text)
    job_id: Mapped[str] = mapped_column(String(32), index=True)
    uses: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[datetime] = mapped_column(UTC, default=now)
    expires_at: Mapped[datetime] = mapped_column(UTC)


class SharedCache(Base):
    __tablename__ = "shared_cache"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(32))
    job_id: Mapped[str] = mapped_column(String(32), index=True)
    value: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    holder: Mapped[str | None] = mapped_column(String(32))
    lease_until: Mapped[datetime | None] = mapped_column(UTC)
    hits: Mapped[int] = mapped_column(Integer)
    expires_at: Mapped[datetime] = mapped_column(UTC)


@lru_cache
def engine():
    url = settings().database_url
    kw = {"connect_args": {"check_same_thread": False, "timeout": 30}} if url.startswith("sqlite") else {
        "pool_pre_ping": True, "pool_size": 5,
        "connect_args": {"options": "-c lock_timeout=20s"}}  # fail loudly rather than wait forever
    return create_engine(url, **kw)


def _wait_for(eng, tries: int = 30) -> None:
    """On first boot Postgres is often slower than we are; wait instead of crash-looping."""
    for attempt in range(tries):
        try:
            eng.connect().close()
            return
        except OperationalError:
            if attempt == tries - 1:
                raise
            time.sleep(2)


APP_ROLE = "shortforge_app"


def init_db() -> None:
    eng = engine()
    _wait_for(eng)
    if eng.dialect.name != "postgresql":
        Base.metadata.create_all(eng)  # unit tests
    elif settings().auto_migrate:
        migrate()
    else:
        _wait_for_schema(eng)


def _alembic():
    from alembic.config import Config
    cfg = Config()
    cfg.set_main_option("script_location", str(Path(__file__).parent / "migrations"))
    return cfg


def _wait_for_schema(eng, tries: int = 30) -> None:
    """Our login can't change the schema, so wait for the step that can."""
    from alembic.script import ScriptDirectory
    from sqlalchemy import inspect
    ours = [r.revision for r in ScriptDirectory.from_config(_alembic()).walk_revisions()]  # newest first
    for attempt in range(tries):
        with eng.connect() as c:
            at = c.scalar(text("SELECT version_num FROM alembic_version")) if inspect(c).has_table("alembic_version") else None
        # A revision we don't know is newer than us: this is an old copy restarting during an upgrade.
        if at and (at == ours[0] or at not in ours):
            return
        if attempt < tries - 1:
            time.sleep(2)
    raise RuntimeError(f"the database is at revision {at}, but this version needs {ours[0]}: run shortforge-admin migrate")


def _limit_app(c) -> None:
    """What the app's own login may do: use the data, but not change its structure or its history."""
    if not c.scalar(text("SELECT 1 FROM pg_roles WHERE rolname = :r"), {"r": APP_ROLE}):
        return  # one login for everything, as in tests and local development
    for sql in (
            f"GRANT USAGE ON SCHEMA public TO {APP_ROLE}",
            f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {APP_ROLE}",
            f"GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO {APP_ROLE}",
            f"REVOKE UPDATE, DELETE ON audit FROM {APP_ROLE}",
            f"REVOKE INSERT, UPDATE, DELETE ON alembic_version FROM {APP_ROLE}",
            f"ALTER SCHEMA adk OWNER TO {APP_ROLE}"):  # ADK creates its own tables
        c.execute(text(sql))
    for (table,) in c.execute(text("SELECT tablename FROM pg_tables WHERE schemaname = 'adk'")).all():
        c.execute(text(f'ALTER TABLE adk."{table}" OWNER TO {APP_ROLE}'))


def migrate() -> None:
    from alembic import command
    from sqlalchemy import inspect
    eng, cfg = engine(), _alembic()
    _wait_for(eng)
    with eng.begin() as c:  # replicas start together; only one migrates
        lock(c, 727001)
        cfg.attributes["connection"] = c
        insp = inspect(c)
        if insp.has_table("jobs") and not insp.has_table("alembic_version"):
            command.stamp(cfg, "0001")
        command.upgrade(cfg, "head")
        _limit_app(c)


def lock(conn, key: int) -> None:
    """Cluster-wide mutex, held until the transaction ends."""
    dialect = conn.get_bind().dialect if isinstance(conn, Session) else conn.dialect
    if dialect.name == "postgresql":
        conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})


def try_lock(s: Session, key: int) -> bool:
    if s.get_bind().dialect.name != "postgresql":
        return True
    return bool(s.scalar(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": key}))


@contextmanager
def session() -> Iterator[Session]:
    with sessionmaker(engine(), expire_on_commit=False).begin() as s:
        yield s
