import os
import tempfile

os.environ.update(
    SF_MODE="mock", SF_SIGNING_KEY="s" * 32, SF_AUDIT_KEY="a" * 32, SF_HIGGSFIELD_KEY="id:secret",
    SF_DATA_DIR=tempfile.mkdtemp(), SF_BOOTSTRAP_API_KEY="sf_test_key_for_unit_tests_only",
    SF_OTLP_ENDPOINT="")
# SF_TEST_DATABASE_URL points the suite at Postgres to exercise real locking.
os.environ["SF_DATABASE_URL"] = os.environ.get(
    "SF_TEST_DATABASE_URL", f"sqlite:///{os.environ['SF_DATA_DIR']}/t.db")

import pytest
from sqlalchemy import text

from shortforge import db
from shortforge.config import settings
from shortforge.schemas import Brief, Source


@pytest.fixture(autouse=True)
def fresh_db():
    eng = db.engine()
    if eng.dialect.name == "postgresql":  # real migrations, real triggers
        with eng.begin() as c:
            c.execute(text("DROP SCHEMA IF EXISTS adk CASCADE; DROP SCHEMA public CASCADE; CREATE SCHEMA public"))
    else:
        db.Base.metadata.drop_all(eng)
    db.init_db()
    yield


@pytest.fixture
def cfg(monkeypatch):
    def set_(**kw):
        for k, v in kw.items():
            monkeypatch.setattr(settings(), k, v)
    return set_


@pytest.fixture
def tenant():
    with db.session() as s:
        t = db.Tenant(name="t1", plan="pro")
        s.add(t)
        s.flush()
        return t


TEXT = "Acme cut onboarding time for small teams. Most teams lose customers in the first week."


@pytest.fixture
def brief():
    return Brief(source_kind="description", brand="Acme", audience="founders", description=TEXT,
                 variants=2, target_seconds=12)


@pytest.fixture
def source():
    return Source(text=TEXT)


@pytest.fixture
def make_job(tenant, brief):
    def make(**kw):
        with db.session() as s:
            j = db.Job(id=db.new_id(), tenant_id=tenant.id, brief=brief.model_dump(mode="json"),
                       files=[], outputs=[], attempts=0, **kw)
            s.add(j)
            s.flush()
            return j
    return make
