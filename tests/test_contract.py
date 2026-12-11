"""Property-based API test: Schemathesis invents requests from our OpenAPI document and checks that
we never crash (5xx), never answer in an undocumented way, and never skip authentication."""
import pytest
import schemathesis
from hypothesis import HealthCheck, settings
from schemathesis.checks import not_a_server_error
from schemathesis.specs.openapi.checks import (
    content_type_conformance,
    response_schema_conformance,
    status_code_conformance,
)

from shortforge.api import http
from shortforge.api.app import app, bootstrap

schema = schemathesis.openapi.from_asgi("/openapi.json", app)


@pytest.fixture(autouse=True)
def ready(fresh_db, monkeypatch):
    bootstrap()
    monkeypatch.setattr(http, "rate_limit", lambda *a, **k: None)  # tested elsewhere


@schema.parametrize()
@settings(max_examples=25, deadline=None,
          suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow,
                                 HealthCheck.filter_too_much])
def test_api_contract(case):
    case.call_and_validate(
        headers={**(case.headers or {}), "x-api-key": "sf_test_key_for_unit_tests_only"},
        checks=(not_a_server_error, status_code_conformance, content_type_conformance,
                response_schema_conformance))


def test_every_v1_route_requires_a_key():
    from fastapi.testclient import TestClient
    c = TestClient(app)
    routes = [(m.upper(), p.replace("{job_id}", "x")) for p, ops in app.openapi()["paths"].items()
              if p.startswith("/v1") for m in ops]
    assert len(routes) >= 11
    for m, p in routes:
        r = c.request(m, p, content=b"{}" if m == "POST" else None)
        assert r.status_code == 401, (m, p, r.status_code)


