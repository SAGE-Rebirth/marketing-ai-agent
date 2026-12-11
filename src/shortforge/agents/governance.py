"""One ADK plugin for everything that must wrap every model and tool call.

A plugin rather than per-agent callbacks: a new agent cannot be added without it.
"""
from google.adk.plugins.base_plugin import BasePlugin

from ..budget import BudgetExceeded, book, plan_of, spent
from ..config import settings
from ..coordination import Deferred
from ..db import Job, new_id, session
from ..telemetry import BLOCKED, LLM_CALLS, LLM_TOKENS, TOOL_CALLS
from .models import price

MAX_TOOL_CALLS = 25


def _unavailable(e: BaseException) -> bool:
    """An outage, quota or key problem: not the job's fault, so it should wait. Timeouts are left out,
    because a prompt that always times out would be paid for again and again."""
    import litellm.exceptions as x
    return isinstance(e, (x.APIConnectionError, x.ServiceUnavailableError, x.InternalServerError,
                          x.BadGatewayError, x.RateLimitError, x.AuthenticationError))


class Governance(BasePlugin):
    def __init__(self, job: Job | None = None, flow: str | None = None):
        super().__init__(name="governance")
        self.job = job
        self.flow = flow
        self.usd = 0.0
        self.cap = settings().llm_job_cap_usd
        self.tool_calls = 0
        if job:  # a retried job keeps what it already spent
            with session() as s:
                self.usd = spent(s, job_id=job.id, kind="llm")
                self.cap = plan_of(s, job.tenant_id).llm_job_usd

    async def before_model_callback(self, *, callback_context, llm_request):
        if self.flow and self.job:  # a swarm spends in parallel, so ask the ledger, not our memory
            with session() as s:
                self.usd = spent(s, job_id=self.job.id, kind="llm")
        if self.usd >= self.cap:
            BLOCKED.labels("llm_budget").inc()
            raise BudgetExceeded(f"LLM spend reached the ${self.cap:.2f} cap for this job")

    async def after_model_callback(self, *, callback_context, llm_response):
        u = llm_response.usage_metadata
        if u is None or llm_response.partial:
            return
        agent = callback_context.agent_name
        tin = u.prompt_token_count or 0
        tout = (u.candidates_token_count or 0) + (u.thoughts_token_count or 0)
        usd = price(llm_response.model_version, tin, tout)
        self.usd += usd
        LLM_CALLS.labels(agent, "ok").inc()
        LLM_TOKENS.labels(agent, "in").inc(tin)
        LLM_TOKENS.labels(agent, "out").inc(tout)
        if self.job:
            with session() as s:
                book(s, self.job, "llm", new_id(), usd, flow=self.flow or f"plan.{agent}", agent=agent, tokens_in=tin, tokens_out=tout,
                     model=llm_response.model_version or settings().llm_model)

    async def on_model_error_callback(self, *, callback_context, llm_request, error):
        LLM_CALLS.labels(callback_context.agent_name, "error").inc()
        if _unavailable(error):
            raise Deferred("the AI service is unavailable", 60) from error

    async def before_tool_callback(self, *, tool, tool_args, tool_context):
        """Chat agent only: a runaway loop stops here, and the model is told why."""
        self.tool_calls += 1
        if self.tool_calls > MAX_TOOL_CALLS:
            BLOCKED.labels("tool_loop").inc()
            return {"error": "tool-call limit reached; summarise what you have and ask the user"}

    async def after_tool_callback(self, *, tool, tool_args, tool_context, result):
        TOOL_CALLS.labels(tool.name, "ok").inc()

    async def on_tool_error_callback(self, *, tool, tool_args, tool_context, error):
        TOOL_CALLS.labels(tool.name, "error").inc()
