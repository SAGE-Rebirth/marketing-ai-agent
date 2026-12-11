"""A swarm worker. Run as many as you like, on as many machines: Temporal shares out the agents."""
import asyncio
import signal
from datetime import timedelta

import structlog
from google.protobuf.duration_pb2 import Duration
from prometheus_client import start_http_server
from temporalio.api.workflowservice.v1 import DescribeNamespaceRequest, RegisterNamespaceRequest
from temporalio.service import RPCError, RPCStatusCode
from temporalio.worker import Worker

from .. import telemetry
from ..config import settings
from ..coordination import Deferred
from ..db import init_db
from . import activities
from .client import connect
from .workflow import QUEUE, CampaignSwarm

log = structlog.get_logger("swarm")


def build(client) -> Worker:
    return Worker(client, task_queue=QUEUE, workflows=[CampaignSwarm], activities=activities.ALL,
                  max_concurrent_activities=settings().swarm_per_worker,
                  graceful_shutdown_timeout=timedelta(seconds=100))


async def ensure_namespace(client) -> None:
    """First run on a fresh self-hosted server. Temporal Cloud namespaces already exist."""
    name = settings().temporal_namespace
    try:
        await client.workflow_service.describe_namespace(DescribeNamespaceRequest(namespace=name))
    except RPCError as e:
        if e.status is not RPCStatusCode.NOT_FOUND:
            raise
        week = Duration(seconds=7 * 86400)
        await client.workflow_service.register_namespace(
            RegisterNamespaceRequest(namespace=name, workflow_execution_retention_period=week))


async def run() -> None:
    stop = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stop.set)
    while not stop.is_set():
        try:
            client = await connect()
            await ensure_namespace(client)
            async with build(client):
                log.info("swarm_worker_ready", agents=settings().swarm_per_worker)
                await stop.wait()
        except (Deferred, RPCError, RuntimeError) as e:
            # Temporal starting, restarting, or its new namespace not visible yet.
            log.warning("waiting_for_temporal", reason=str(e)[:120])
            await asyncio.sleep(3)


def main() -> None:
    telemetry.setup("swarm")
    init_db()
    start_http_server(settings().metrics_port)
    asyncio.run(run())


if __name__ == "__main__":
    main()
