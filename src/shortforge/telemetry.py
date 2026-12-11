"""Logs (JSON, redacted), metrics (Prometheus) and traces (OTLP)."""
import logging
import os
import re
from collections.abc import MutableMapping
from typing import Any

import structlog
from prometheus_client import Counter, Gauge, Histogram

JOBS = Counter("sf_jobs_total", "Jobs reaching a terminal or waiting state", ["status"])
STAGE = Histogram("sf_stage_seconds", "Stage duration", ["stage"],
                  buckets=(1, 5, 15, 30, 60, 120, 300, 600, 1200))
LLM_CALLS = Counter("sf_llm_calls_total", "LLM calls", ["agent", "outcome"])
LLM_TOKENS = Counter("sf_llm_tokens_total", "LLM tokens", ["agent", "direction"])
TOOL_CALLS = Counter("sf_tool_calls_total", "Tool and provider calls", ["tool", "outcome"])
COST = Counter("sf_cost_usd_total", "Booked spend", ["kind", "flow"])
# Labelled by limit, not tenant: per-tenant series would grow without bound.
SPEND_RATIO = Gauge("sf_spend_ratio", "Committed spend over limit at the last approval", ["limit"])
BREAKER = Gauge("sf_breaker_open", "1 while the circuit breaker is open", ["name"])
SLOTS = Gauge("sf_slots_used", "Shared concurrency slots in use", ["name"])
PAUSED = Gauge("sf_spend_paused", "1 while the operator has paused spending")
GUARD = Counter("sf_guardrail_findings_total", "Guardrail findings that did not block", ["kind"])
LAYER_SECONDS = Histogram("sf_layer_seconds", "Swarm layer duration", ["layer"],
                          buckets=(0.5, 1, 2, 5, 10, 20, 40, 80, 160, 320))
LAYER_SCORE = Histogram("sf_layer_score", "Swarm layer quality, 0-1", ["layer"],
                        buckets=(0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.9, 1))
AGENT_RUNS = Counter("sf_agent_runs_total", "Swarm agent tasks", ["layer", "outcome"])
AGENTS = Gauge("sf_agents_running", "Swarm agents running now", ["layer"])
SWARM_IDLE = Gauge("sf_swarm_idle_seconds", "Longest time any running swarm has gone without progress")
CACHE = Counter("sf_knowledge_total", "Shared knowledge activity", ["event"])
HTTP = Histogram("sf_http_seconds", "HTTP requests", ["method", "route", "status"],
                 buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10))
BLOCKED = Counter("sf_blocked_total", "Actions stopped by a guardrail", ["reason"])
QUALITY = Histogram("sf_critic_score", "Critic scores", ["dimension"], buckets=(1, 2, 3, 4, 5))
RATING = Histogram("sf_founder_rating", "Human ratings", buckets=(1, 2, 3, 4, 5))
QUEUE = Gauge("sf_queue_depth", "Jobs waiting for a worker")
OLDEST = Gauge("sf_queue_oldest_seconds", "Age of the oldest waiting job")
# "Broken" rather than "ok": a process that never checks reports 0, which must not look like an alarm.
AUDIT_BROKEN = Gauge("sf_audit_chain_broken", "1 when the audit chain fails verification")
HEARTBEAT = Gauge("sf_worker_heartbeat_timestamp", "Unix time of the last worker loop")

_SECRET_KEY = re.compile(r"key|secret|token$|password|authorization|email|sig$", re.IGNORECASE)
_SECRET_VAL = re.compile(r"(sf_[A-Za-z0-9_-]{20,}|sk-[A-Za-z0-9_-]{16,}|Bearer\s+\S+|Key\s+\S+:\S+)")


def redact(_, __, event: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    for k, v in list(event.items()):
        if k not in ("event", "idempotency_key") and _SECRET_KEY.search(k):
            event[k] = "[redacted]"
        elif isinstance(v, str):
            event[k] = _SECRET_VAL.sub("[redacted]", v)
    return event


def _trace(_, __, event: MutableMapping[str, Any]) -> MutableMapping[str, Any]:
    """Put the trace id on each log line, so a log leads straight to its trace."""
    from opentelemetry import trace
    ctx = trace.get_current_span().get_span_context()
    if ctx.is_valid:
        event["trace_id"] = f"{ctx.trace_id:032x}"
    return event


def setup(service: str) -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # httpx logs full URLs at INFO, which would leak signed query strings.
    logging.getLogger("httpx").setLevel(logging.WARNING)
    structlog.configure(processors=[
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.format_exc_info,
        _trace,
        redact,
        structlog.processors.JSONRenderer(),
    ])
    structlog.contextvars.bind_contextvars(service=service)
    _tracing(service)


def _tracing(service: str) -> None:
    from .config import settings
    cfg = settings()
    if not cfg.otlp_endpoint:
        return
    # ADK puts whole prompts and answers in its spans unless told not to. Customer content doesn't
    # belong in a trace store: we can't erase it there. Set to "true" to debug with test data.
    os.environ.setdefault("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS", "false")
    # ADK emits OpenTelemetry GenAI spans itself; registering a provider is all that is needed.
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    raw = cfg.otlp_headers.get_secret_value()
    headers = dict(h.split("=", 1) for h in raw.split(",") if "=" in h)
    provider = TracerProvider(resource=Resource.create({"service.name": f"shortforge-{service}"}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(
        endpoint=cfg.otlp_endpoint.rstrip("/") + "/v1/traces", headers=headers)))
    trace.set_tracer_provider(provider)
