"""Cross-cutting HTTP concerns: request ids, access logs, limits, error format, auth."""
import contextlib
import hashlib
import hmac
import ipaddress
import re
import time
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Annotated

import structlog
from fastapi import Depends, FastAPI, Header, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from sqlalchemy import select
from starlette.exceptions import HTTPException as StarletteHTTPException

from .. import telemetry
from ..config import settings
from ..coordination import Deferred, hit
from ..db import ApiKey, Tenant, new_id, now, session
from ..plans import Plan, limits
from ..security import hash_key

log = structlog.get_logger("http")
_RID = re.compile(r"^[A-Za-z0-9-]{8,40}$")
BAD_KEYS_PER_MIN = 20


def problem(request: Request, status: int, detail, headers=None) -> JSONResponse:
    """RFC 9457 problem details, plus the request id to quote to support."""
    return JSONResponse(
        {"type": "about:blank", "title": HTTPStatus(status).phrase, "status": status, "detail": detail,
         "request_id": getattr(request.state, "request_id", None)},
        status, headers, media_type="application/problem+json")


def install(app: FastAPI) -> None:
    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, e: StarletteHTTPException):
        return problem(request, e.status_code, e.detail, e.headers)

    @app.exception_handler(Deferred)
    async def _unavailable(request: Request, e: Deferred):
        return problem(request, 503, str(e), {"Retry-After": str(e.seconds)})

    @app.exception_handler(RequestValidationError)
    async def _invalid(request: Request, e: RequestValidationError):
        # Never echo the input back: it may hold secrets.
        return problem(request, 422, [{"loc": [str(x) for x in d["loc"]], "msg": d["msg"]} for d in e.errors()])

    @app.middleware("http")
    async def envelope(request: Request, call_next):
        given = request.headers.get("x-request-id", "")
        rid = request.state.request_id = given if _RID.match(given) else new_id()
        started, status = time.perf_counter(), 500
        with structlog.contextvars.bound_contextvars(request_id=rid):
            try:
                r = _too_big(request) or await call_next(request)
                status = r.status_code
            except Exception:
                log.exception("unhandled_error")
                r = problem(request, 500, "internal error")
            # The route template, never the raw path: review links carry their signature in the URL.
            route = getattr(request.scope.get("route"), "path", "unmatched")
            took = time.perf_counter() - started
            telemetry.HTTP.labels(request.method if status != 405 else "other", route, str(status)).observe(took)
            if route not in ("/healthz", "/readyz"):
                log.info("request", method=request.method, route=route, status=status,
                         ms=round(took * 1000, 1), tenant=getattr(request.state, "tenant", None))
        for k, v in {**_HEADERS, "X-Request-ID": rid, **getattr(request.state, "limit_headers", {})}.items():
            r.headers[k] = v
        return r


_HEADERS = {
    "X-Content-Type-Options": "nosniff", "X-Frame-Options": "DENY", "Referrer-Policy": "no-referrer",
    "Strict-Transport-Security": "max-age=31536000", "Cache-Control": "no-store",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


def _too_big(request: Request) -> Response | None:
    if request.method != "POST":
        return None
    length = request.headers.get("content-length", "")
    if not length.isdigit():
        return problem(request, 411, "a Content-Length header is required")
    if int(length) > settings().max_upload_mb * 1_000_000:
        return problem(request, 413, "the request is too large")
    return None


def client_id(request: Request) -> str:
    """Pseudonymous: rate limiting needs to tell callers apart, not to store who they are."""
    ip = request.client.host if request.client else "unknown"
    if ":" in ip:  # one IPv6 user owns a whole /64, so count that as one caller
        with contextlib.suppress(ValueError):
            ip = str(ipaddress.ip_network(f"{ip.split('%')[0]}/64", strict=False))
    return hmac.new(settings().signing_key.get_secret_value().encode(), ip.encode(), hashlib.sha256).hexdigest()[:32]


def rate_limit(request: Request, key: str, limit: int) -> None:
    ok, left, reset = hit(key, limit)
    request.state.limit_headers = {"X-RateLimit-Limit": str(limit), "X-RateLimit-Remaining": str(left),
                                   "X-RateLimit-Reset": str(reset)}
    if not ok:
        telemetry.BLOCKED.labels("rate_limit").inc()
        raise HTTPException(429, f"too many requests; try again in {reset}s", {"Retry-After": str(reset)})


def rate_limit_ip(request: Request, purpose: str, limit: int) -> None:
    rate_limit(request, f"{purpose}:{client_id(request)}", limit)


@dataclass(frozen=True)
class Caller:
    tenant: Tenant
    key_id: str
    plan: Plan
    scopes: frozenset = field(default_factory=frozenset)

    @property
    def id(self) -> str:
        return self.tenant.id

    @property
    def actor(self) -> str:
        return f"key:{self.key_id[:12]}"


def need(scope: str):
    def dep(request: Request, x_api_key: Annotated[str, Header(description="Your API key")] = "") -> Caller:
        with session() as s:
            k = s.scalar(select(ApiKey).where(ApiKey.key_hash == hash_key(x_api_key)))
            t = s.get(Tenant, k.tenant_id) if k else None
        if k is None or t is None or k.revoked_at or (k.expires_at and k.expires_at < now()):
            rate_limit_ip(request, "badkey", BAD_KEYS_PER_MIN)  # slows guessing
            raise HTTPException(401, "missing, invalid, expired or revoked API key")
        request.state.tenant = t.id
        plan = limits(t.plan)
        rate_limit(request, f"t:{t.id}", plan.requests_per_min)
        if t.status != "active":
            raise HTTPException(403, "this account is suspended")
        if scope not in k.scopes:
            telemetry.BLOCKED.labels("scope").inc()
            raise HTTPException(403, f"this key lacks the '{scope}' permission")
        return Caller(t, k.id, plan, frozenset(k.scopes))
    return dep


Reader = Annotated[Caller, Depends(need("read"))]
Writer = Annotated[Caller, Depends(need("write"))]
Approver = Annotated[Caller, Depends(need("approve"))]
