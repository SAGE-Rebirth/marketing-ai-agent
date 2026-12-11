"""Plans, scoped API keys, limits, distributed coordination, exact money, append-only audit."""
import sqlalchemy as sa
from alembic import op

revision = "0002"
down_revision = "0001"
TS = sa.DateTime(timezone=True)
MONEY = sa.Numeric(14, 6)


def upgrade():
    op.add_column("tenants", sa.Column("plan", sa.String(20), nullable=False, server_default="free"))
    op.add_column("tenants", sa.Column("status", sa.String(12), nullable=False, server_default="active"))
    op.execute("UPDATE tenants SET plan = 'pro'")  # v0.1 tenants had no caps; don't cut them off
    op.create_table(
        "api_keys",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column("tenant_id", sa.String(32), sa.ForeignKey("tenants.id"), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("key_hash", sa.String(64), nullable=False, unique=True),
        sa.Column("scopes", sa.JSON, nullable=False),
        sa.Column("expires_at", TS), sa.Column("revoked_at", TS),
        sa.Column("created_at", TS, nullable=False))
    op.create_index("ix_api_keys_tenant_id", "api_keys", ["tenant_id"])
    op.execute("""INSERT INTO api_keys (id, tenant_id, name, key_hash, scopes, created_at)
                  SELECT id, id, 'original', key_hash, '["read","write","approve"]', created_at FROM tenants""")
    op.drop_column("tenants", "key_hash")

    for c in (sa.Column("request_id", sa.String(40)), sa.Column("idem_key", sa.String(64)),
              sa.Column("idem_hash", sa.String(64)), sa.Column("not_before", TS),
              sa.Column("purged_at", TS)):
        op.add_column("jobs", c)
    op.create_unique_constraint("uq_jobs_tenant_idem", "jobs", ["tenant_id", "idem_key"])

    op.add_column("costs", sa.Column("flow", sa.String(30), nullable=False, server_default="unknown"))
    op.execute("""UPDATE costs SET flow = CASE WHEN kind = 'video' THEN 'video.generate'
                  ELSE 'plan.' || coalesce(detail->>'agent', 'unknown') END""")
    for table, col in (("costs", "usd"), ("shots", "usd"), ("jobs", "approved_usd")):
        op.alter_column(table, col, type_=MONEY, existing_type=sa.Float(), existing_nullable=False)

    op.create_table("rate_windows", sa.Column("key", sa.String(80), primary_key=True),
                    sa.Column("window", sa.Integer, primary_key=True),
                    sa.Column("hits", sa.Integer, nullable=False))
    op.create_table("slots", sa.Column("id", sa.String(32), primary_key=True),
                    sa.Column("name", sa.String(40), nullable=False), sa.Column("until", TS, nullable=False))
    op.create_index("ix_slots_name", "slots", ["name"])
    op.create_table("breakers", sa.Column("name", sa.String(40), primary_key=True),
                    sa.Column("failures", sa.Integer, nullable=False), sa.Column("open_until", TS))
    op.create_table("flags", sa.Column("name", sa.String(40), primary_key=True),
                    sa.Column("value", sa.String(200), nullable=False))

    # The app's own database user can't quietly rewrite history, even through a bug.
    op.execute("""CREATE FUNCTION audit_append_only() RETURNS trigger AS $$
                  BEGIN RAISE EXCEPTION 'audit is append-only'; END $$ LANGUAGE plpgsql""")
    op.execute("""CREATE TRIGGER audit_append_only BEFORE UPDATE OR DELETE OR TRUNCATE ON audit
                  FOR EACH STATEMENT EXECUTE FUNCTION audit_append_only()""")
    op.execute("CREATE SCHEMA IF NOT EXISTS adk")  # ADK session tables live apart from ours
