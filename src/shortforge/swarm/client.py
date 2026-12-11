"""Talking to Temporal. If it can't be reached, work waits instead of failing."""
import asyncio

from temporalio.client import Client, TLSConfig
from temporalio.common import WorkflowIDReusePolicy
from temporalio.exceptions import WorkflowAlreadyStartedError
from temporalio.service import RPCError

from ..config import settings
from ..coordination import Deferred
from .workflow import QUEUE, CampaignSwarm, SwarmInput


async def connect() -> Client:
    c = settings()
    key = c.temporal_api_key.get_secret_value()
    try:
        return await asyncio.wait_for(Client.connect(
            c.temporal_address, namespace=c.temporal_namespace, api_key=key or None,
            tls=TLSConfig() if key or c.temporal_tls else False), 10)
    except (RuntimeError, TimeoutError, OSError) as e:
        raise Deferred("the swarm orchestrator is unavailable", 30) from e


async def start(job_id: str, parallel: int, pause_after: list[str]) -> None:
    """Idempotent: the job id is the workflow id, so a second start changes nothing."""
    c = settings()
    client = await connect()
    try:
        await client.start_workflow(
            CampaignSwarm.run, SwarmInput(job_id, parallel, pause_after, c.approval_days), id=job_id,
            task_queue=QUEUE, id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE)
    except WorkflowAlreadyStartedError:
        pass
    except RPCError as e:
        raise Deferred("the swarm orchestrator is unavailable", 30) from e


async def decide(job_id: str, layer: str, approved: bool) -> None:
    try:
        await (await connect()).get_workflow_handle(job_id).signal(CampaignSwarm.decide, args=[layer, approved])
    except RPCError as e:
        raise Deferred("the swarm orchestrator is unavailable", 30) from e


async def cancel(job_id: str) -> None:
    try:
        await (await connect()).get_workflow_handle(job_id).cancel()
    except RPCError:
        pass  # already finished; the job's status stops any remaining work
