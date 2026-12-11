"""The swarm orchestrator: a Temporal workflow.

It only coordinates. It passes ids and counts, never customer content, so nothing personal is
stored in Temporal's history. If any machine dies, Temporal resumes from the last finished step.
"""
import asyncio
from dataclasses import dataclass, field
from datetime import timedelta

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, is_cancelled_exception

QUEUE = "swarm"
LAYER_ORDER = ["research", "strategy", "writing", "review"]


@dataclass
class SwarmInput:
    job_id: str
    parallel: int = 8                    # most agents one job may run at once
    pause_after: list[str] = field(default_factory=list)
    review_days: int = 7
    agent_timeout_s: int = 300


def _ends_the_job(e: ActivityError) -> bool:
    """Out of money, or stopped by a person: not one agent's bad luck."""
    return isinstance(e.cause, ApplicationError) and e.cause.type in ("BudgetExceeded", "Stopped")


@workflow.defn(name="CampaignSwarm")
class CampaignSwarm:
    def __init__(self) -> None:
        self.decisions: dict[str, bool] = {}
        self.at = "starting"

    @workflow.signal
    def decide(self, layer: str, approved: bool) -> None:
        self.decisions.setdefault(layer, approved)  # first answer wins

    @workflow.query
    def where(self) -> str:
        return self.at

    async def _do(self, name: str, *args, timeout: int = 60):
        """No retry limit here: activities mark a real failure as final, and wait out everything else."""
        return await workflow.execute_activity(
            name, args=args, start_to_close_timeout=timedelta(seconds=timeout),
            schedule_to_close_timeout=timedelta(hours=24),
            heartbeat_timeout=timedelta(seconds=30),  # a dead worker is noticed within 30 seconds
            retry_policy=RetryPolicy(initial_interval=timedelta(seconds=1), backoff_coefficient=2,
                                     maximum_interval=timedelta(seconds=60)))

    @workflow.run
    async def run(self, p: SwarmInput) -> str:
        try:
            self.at = "intake"
            await self._do("intake", p.job_id, timeout=1800)
            gate = asyncio.Semaphore(p.parallel)
            for layer in LAYER_ORDER:
                self.at = layer
                n = await self._do("open_layer", p.job_id, layer)

                async def agent(i: int, layer: str = layer) -> None:
                    async with gate:
                        await self._do("run_agent", p.job_id, layer, i, timeout=p.agent_timeout_s)
                # One agent failing must not sink its siblings; close_layer decides if enough survived.
                results = await asyncio.gather(*(agent(i) for i in range(n)), return_exceptions=True)
                for r in results:
                    if isinstance(r, BaseException) and (
                            is_cancelled_exception(r) or not isinstance(r, ActivityError) or _ends_the_job(r)):
                        raise r
                await self._do("close_layer", p.job_id, layer)
                if layer in p.pause_after and not await self._person_agrees(p, layer):
                    return "rejected"
            self.at = "finish"
            await self._do("finish", p.job_id, timeout=300)
            return "planned"
        except ActivityError as e:
            if is_cancelled_exception(e):
                raise
            cause = e.cause
            kind = cause.type if isinstance(cause, ApplicationError) else type(cause).__name__
            await self._do("fail", p.job_id, kind or "Error", self.at)
            return "failed"

    async def _person_agrees(self, p: SwarmInput, layer: str) -> bool:
        await self._do("ask_person", p.job_id, layer)
        self.at = f"waiting for a person: {layer}"
        try:
            await workflow.wait_condition(lambda: layer in self.decisions, timeout=timedelta(days=p.review_days))
        except TimeoutError:
            await self._do("stop", p.job_id, "expired")
            return False
        if not self.decisions[layer]:
            await self._do("stop", p.job_id, "rejected")
            return False
        await self._do("resume", p.job_id)
        return True
