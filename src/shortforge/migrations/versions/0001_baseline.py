"""Schema as shipped in v0.1 (databases created before migrations existed are stamped here)."""
from alembic import op

revision = "0001"
down_revision = None

DDL = """
CREATE TABLE public.audit (
    seq integer NOT NULL,
    ts character varying(40) NOT NULL,
    tenant_id character varying(32) NOT NULL,
    actor character varying(80) NOT NULL,
    action character varying(60) NOT NULL,
    target character varying(80) NOT NULL,
    detail json NOT NULL,
    prev_hash character varying(64) NOT NULL,
    hash character varying(64) NOT NULL
);
CREATE SEQUENCE public.audit_seq_seq
    AS integer
    START WITH 1
    INCREMENT BY 1
    NO MINVALUE
    NO MAXVALUE
    CACHE 1;
ALTER SEQUENCE public.audit_seq_seq OWNED BY public.audit.seq;
CREATE TABLE public.costs (
    id character varying(32) NOT NULL,
    tenant_id character varying(32) NOT NULL,
    job_id character varying(32) NOT NULL,
    kind character varying(10) NOT NULL,
    ref character varying(64) NOT NULL,
    usd double precision NOT NULL,
    detail json NOT NULL,
    created_at timestamp with time zone NOT NULL
);
CREATE TABLE public.jobs (
    id character varying(32) NOT NULL,
    tenant_id character varying(32) NOT NULL,
    status character varying(20) NOT NULL,
    brief json NOT NULL,
    files json NOT NULL,
    source json,
    plan json,
    outputs json NOT NULL,
    approved_usd double precision NOT NULL,
    approved_at timestamp with time zone,
    error text,
    attempts integer NOT NULL,
    lease_token character varying(32),
    lease_until timestamp with time zone,
    created_at timestamp with time zone NOT NULL,
    updated_at timestamp with time zone NOT NULL
);
CREATE TABLE public.ratings (
    id character varying(32) NOT NULL,
    job_id character varying(32) NOT NULL,
    output_idx integer NOT NULL,
    score integer NOT NULL,
    would_pay boolean NOT NULL,
    comment text NOT NULL,
    email character varying(200) NOT NULL,
    created_at timestamp with time zone NOT NULL
);
CREATE TABLE public.shots (
    key character varying(36) NOT NULL,
    job_id character varying(32) NOT NULL,
    endpoint character varying(200) NOT NULL,
    payload json NOT NULL,
    usd double precision NOT NULL,
    status character varying(20) NOT NULL,
    request_id character varying(64),
    path character varying(500),
    created_at timestamp with time zone NOT NULL
);
CREATE TABLE public.tenants (
    id character varying(32) NOT NULL,
    name character varying(80) NOT NULL,
    key_hash character varying(64) NOT NULL,
    created_at timestamp with time zone NOT NULL
);
ALTER TABLE ONLY public.audit ALTER COLUMN seq SET DEFAULT nextval('public.audit_seq_seq'::regclass);
ALTER TABLE ONLY public.audit
    ADD CONSTRAINT audit_pkey PRIMARY KEY (seq);
ALTER TABLE ONLY public.costs
    ADD CONSTRAINT costs_kind_ref_key UNIQUE (kind, ref);
ALTER TABLE ONLY public.costs
    ADD CONSTRAINT costs_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT jobs_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.ratings
    ADD CONSTRAINT ratings_pkey PRIMARY KEY (id);
ALTER TABLE ONLY public.shots
    ADD CONSTRAINT shots_pkey PRIMARY KEY (key);
ALTER TABLE ONLY public.tenants
    ADD CONSTRAINT tenants_key_hash_key UNIQUE (key_hash);
ALTER TABLE ONLY public.tenants
    ADD CONSTRAINT tenants_name_key UNIQUE (name);
ALTER TABLE ONLY public.tenants
    ADD CONSTRAINT tenants_pkey PRIMARY KEY (id);
CREATE INDEX ix_audit_tenant_id ON public.audit USING btree (tenant_id);
CREATE INDEX ix_costs_created_at ON public.costs USING btree (created_at);
CREATE INDEX ix_costs_job_id ON public.costs USING btree (job_id);
CREATE INDEX ix_costs_tenant_id ON public.costs USING btree (tenant_id);
CREATE INDEX ix_jobs_status ON public.jobs USING btree (status);
CREATE INDEX ix_jobs_tenant_id ON public.jobs USING btree (tenant_id);
CREATE INDEX ix_ratings_job_id ON public.ratings USING btree (job_id);
CREATE INDEX ix_shots_job_id ON public.shots USING btree (job_id);
ALTER TABLE ONLY public.jobs
    ADD CONSTRAINT jobs_tenant_id_fkey FOREIGN KEY (tenant_id) REFERENCES public.tenants(id);
ALTER TABLE ONLY public.ratings
    ADD CONSTRAINT ratings_job_id_fkey FOREIGN KEY (job_id) REFERENCES public.jobs(id);
ALTER TABLE ONLY public.shots
    ADD CONSTRAINT shots_job_id_fkey FOREIGN KEY (job_id) REFERENCES public.jobs(id);
"""


def upgrade():
    for stmt in DDL.split(";"):
        if stmt.strip():
            op.execute(stmt)
