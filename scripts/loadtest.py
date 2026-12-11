"""Load and chaos test. Use a throwaway stack: it creates customers and kills a container.

    docker compose stop
    SF_MOCK_LATENCY_S=1 docker compose -p sf-load up -d --wait --scale renderer=2 --scale swarm=2
    uv run python scripts/loadtest.py sf-load
    docker compose -p sf-load down -v
"""
import asyncio
import json
import statistics as st
import subprocess
import sys
import time

import httpx

P = sys.argv[1] if len(sys.argv) > 1 else sys.exit(__doc__)
BRIEF = {"source_kind": "description", "brand": "Load", "audience": "testers", "variants": 2, "target_seconds": 12,
         "description": "Load testing helps small teams sleep at night."}


def sh(*a: str) -> str:
    return subprocess.run(["docker", "compose", "-p", P, *a], check=True, capture_output=True, text=True).stdout


def customer(i: int) -> str:
    out = sh("exec", "-T", "api", "shortforge-admin", "add", f"load-{i}", "--plan", "pro")
    return next(x for x in out.splitlines() if x.startswith("sf_"))


async def api_load(c: httpx.AsyncClient, keys: list[str], total: int, width: int) -> None:
    sem, times, codes = asyncio.Semaphore(width), [], {}

    async def one(i):
        async with sem:
            t = time.perf_counter()
            r = await c.get("/v1/jobs", headers={"x-api-key": keys[i % len(keys)]})
            times.append((time.perf_counter() - t) * 1000)
            codes[r.status_code] = codes.get(r.status_code, 0) + 1
    t = time.perf_counter()
    await asyncio.gather(*(one(i) for i in range(total)))
    q = st.quantiles(times, n=100)
    print(f"API   {total} requests, {width} at once: {total / (time.perf_counter() - t):.0f}/s, "
          f"p50 {q[49]:.0f} ms, p95 {q[94]:.0f} ms, p99 {q[98]:.0f} ms, statuses {codes}")
    assert not any(k >= 500 for k in codes), "server errors under load"


async def chaos(c: httpx.AsyncClient, keys: list[str], n: int) -> None:
    async def state(jid, k):
        return (await c.get(f"/v1/jobs/{jid}", headers={"x-api-key": k})).json()

    async def until(jobs, ok, secs):
        end = time.time() + secs
        while time.time() < end:
            now = [await state(*j) for j in jobs]
            if all(x["status"] in ok for x in now):
                return now
            await asyncio.sleep(2)
        sys.exit(f"stuck: {[x['status'] for x in now]}")
    t = time.time()
    jobs = []
    for i in range(n):
        k = keys[i % len(keys)]
        r = await c.post("/v1/jobs", headers={"x-api-key": k}, files={"brief": (None, json.dumps(BRIEF))})
        jobs.append((r.raise_for_status().json()["id"], k))
    await until(jobs, ("awaiting_approval",), 180)
    print(f"plan  {n} jobs planned in {time.time() - t:.0f}s")
    t = time.time()
    for jid, k in jobs:
        (await c.post(f"/v1/jobs/{jid}/approve", headers={"x-api-key": k}, json={"max_usd": 5})).raise_for_status()
    await asyncio.sleep(6)
    victim = sh("ps", "-q", "renderer").split()[0]
    subprocess.run(["docker", "kill", victim], check=True, capture_output=True)
    print("chaos killed one renderer mid-render")
    done = await until(jobs, ("done", "partial", "failed"), 600)
    print(f"render {n} jobs in {time.time() - t:.0f}s: {[x['status'] for x in done].count('done')} done")
    assert all(x["status"] == "done" for x in done), [x["error"] for x in done]
    for x in done:
        assert abs(x["cost_usd"]["by_flow"]["video.generate"] - x["plan"]["estimate_usd"]) < 0.001, "wrong charge"
    print("money every job charged exactly its quote, once")
    print("audit", sh("exec", "-T", "api", "shortforge-admin", "verify-audit").strip())


async def swarm(c: httpx.AsyncClient, keys: list[str], n: int) -> None:
    """Several swarms at once; kill a swarm worker in the middle."""
    jobs, t = [], time.time()
    for i in range(n):
        r = await c.post("/v1/jobs", headers={"x-api-key": keys[i]}, files={
            "brief": (None, json.dumps({**BRIEF, "mode": "swarm"}))})
        jobs.append((r.raise_for_status().json()["id"], keys[i]))
    await asyncio.sleep(4)
    workers = sh("ps", "-q", "swarm").split()
    subprocess.run(["docker", "kill", workers[0]], check=True, capture_output=True)
    print(f"chaos killed one of {len(workers)} swarm workers mid-swarm")
    for jid, k in jobs:
        for _ in range(240):
            j = (await c.get(f"/v1/jobs/{jid}", headers={"x-api-key": k})).json()
            if j["status"] in ("awaiting_approval", "failed"):
                break
            await asyncio.sleep(1)
        assert j["status"] == "awaiting_approval", (j["status"], j["error"])
    all_layers = [(await c.get(f"/v1/jobs/{jid}/layers", headers={"x-api-key": k})).json()["layers"] for jid, k in jobs]
    runs = [r for ls in all_layers for x in ls for r in x["runs"]]
    work = sum(r["ms"] for r in runs) / 1000
    print(f"swarm {n} swarms, {len(runs)} agent tasks on {len({r['worker'] for r in runs})} workers in {time.time() - t:.0f}s "
          f"({work:.0f}s of agent work); {sum(r['attempts'] > 1 for r in runs)} tasks restarted elsewhere, "
          f"{sum(r['status'] == 'failed' for r in runs)} failed")


async def main() -> None:
    keys = [customer(i) for i in range(20)]
    async with httpx.AsyncClient(base_url="http://localhost:8080", timeout=60,
                                 limits=httpx.Limits(max_connections=60)) as c:
        await api_load(c, keys, 4000, 40)
        await chaos(c, keys, 12)
        await swarm(c, keys, 6)


asyncio.run(main())
