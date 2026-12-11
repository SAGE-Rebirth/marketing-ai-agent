"""Agent swarm: per-layer and per-agent records, and the shared knowledge cache."""
import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
TS = sa.DateTime(timezone=True)
MONEY = sa.Numeric(14, 6)


def upgrade():
    op.create_table(
        "layer_runs",
        sa.Column("job_id", sa.String(32), sa.ForeignKey("jobs.id"), primary_key=True),
        sa.Column("layer", sa.String(20), primary_key=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("score", sa.Float), sa.Column("detail", sa.JSON, nullable=False),
        sa.Column("started_at", TS, nullable=False), sa.Column("finished_at", TS))
    op.create_table(
        "agent_runs",
        sa.Column("id", sa.String(80), primary_key=True),
        sa.Column("job_id", sa.String(32), sa.ForeignKey("jobs.id"), nullable=False),
        sa.Column("layer", sa.String(20), nullable=False), sa.Column("idx", sa.Integer, nullable=False),
        sa.Column("agent", sa.String(40), nullable=False), sa.Column("status", sa.String(12), nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False), sa.Column("cached", sa.Boolean, nullable=False),
        sa.Column("ms", sa.Integer, nullable=False), sa.Column("worker", sa.String(80), nullable=False),
        sa.Column("output", sa.JSON), sa.Column("error", sa.String(200)), sa.Column("trace_id", sa.String(32)),
        sa.Column("updated_at", TS, nullable=False))
    op.create_index("ix_agent_runs_job_id", "agent_runs", ["job_id"])
    op.create_table(
        "knowledge",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.String(32), nullable=False), sa.Column("brand", sa.String(80), nullable=False),
        sa.Column("kind", sa.String(30), nullable=False), sa.Column("claim", sa.Text, nullable=False),
        sa.Column("quote", sa.Text, nullable=False), sa.Column("job_id", sa.String(32), nullable=False),
        sa.Column("uses", sa.Integer, nullable=False), sa.Column("created_at", TS, nullable=False),
        sa.Column("expires_at", TS, nullable=False))
    op.create_index("ix_knowledge_tenant_brand", "knowledge", ["tenant_id", "brand"])
    op.create_index("ix_knowledge_job_id", "knowledge", ["job_id"])
    op.create_table(
        "shared_cache",
        sa.Column("key", sa.String(64), primary_key=True),
        sa.Column("tenant_id", sa.String(32), nullable=False), sa.Column("job_id", sa.String(32), nullable=False),
        sa.Column("value", sa.JSON), sa.Column("holder", sa.String(32)), sa.Column("lease_until", TS),
        sa.Column("hits", sa.Integer, nullable=False), sa.Column("expires_at", TS, nullable=False))
    op.create_index("ix_shared_cache_job_id", "shared_cache", ["job_id"])
