"""Agent graph, Higgsfield client, worker recovery, and the HTTP end-to-end flow."""
import json
import subprocess
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient
from google.adk.models import LlmResponse
from google.genai import types
from sqlalchemy import func, select

from shortforge import audit, budget, db, worker
from shortforge.agents import governance
from shortforge.agents.models import MockLlm
from shortforge.agents.workflow import UnsafeScript, create_plan
from shortforge.config import settings
from shortforge.higgsfield import (
    GenerationFailed,
    Higgsfield,
    MockHiggsfield,
    ProviderError,
)
from shortforge.media.ffmpeg import probe
from shortforge.pipeline import LeaseLost, save, shot_key
from shortforge.schemas import Beat, Critique, ScriptSet, Strategy

KEY = {"x-api-key": "sf_test_key_for_unit_tests_only"}


class Scripted(MockLlm):
    """MockLlm whose replies can be altered: fn(agent_schema, call_no, default) -> reply (dict or raw str)"""
    fn: object = None
    calls: list = []
    prompts: list = []

    async def generate_content_async(self, llm_request, stream=False):
        async for r in super().generate_content_async(llm_request):
            schema = llm_request.config.response_schema
            self.calls.append(schema)
            self.prompts.append("".join(p.text or "" for c in llm_request.contents for p in c.parts))
            out = self.fn(schema, self.calls.count(schema), json.loads(r.content.parts[0].text))
            out = out if isinstance(out, str) else json.dumps(out)
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=out)]),
                              usage_metadata=r.usage_metadata)


def scripted(fn):
    return Scripted(model="m", fn=fn, calls=[], prompts=[])


def same(schema, n, d):
    return d


# --- agent graph ---
async def test_plan_happy_path_uses_three_calls(brief, source):
    m = scripted(same)
    p = await create_plan(brief, source, model=m)
    assert p.passed and p.revisions == 0 and len(p.shorts) == 2
    assert m.calls == [Strategy, ScriptSet, Critique]


async def test_failed_check_is_sent_back_without_paying_for_a_critic(brief, source):
    def fn(schema, n, d):
        if schema is ScriptSet and n == 1:
            d["shorts"][0]["hook"] = "Grow 300% now"
        return d
    m = scripted(fn)
    p = await create_plan(brief, source, model=m)
    assert p.revisions == 1 and m.calls == [Strategy, ScriptSet, ScriptSet, Critique]
    assert "not in the source: 300" in m.prompts[2]


async def test_low_critic_score_triggers_revision(brief, source):
    def fn(schema, n, d):
        if schema is Critique and n == 1:
            d |= {"hook": 2, "issues": ["hook is generic"]}
        return d
    m = scripted(fn)
    p = await create_plan(brief, source, model=m)
    assert p.passed and p.revisions == 1 and "hook is generic" in m.prompts[3]


async def test_revisions_are_capped_and_flagged(brief, source):
    m = scripted(lambda s, n, d: d | {"hook": 1} if s is Critique else d)
    p = await create_plan(brief, source, model=m)
    assert not p.passed and p.revisions == 2 and "not satisfied" in p.warnings[0]


async def test_unsafe_script_never_gets_through(brief, source):
    def fn(schema, n, d):
        if schema is ScriptSet:
            d["shorts"][0]["cta"] = "Guaranteed results"
        return d
    with pytest.raises(UnsafeScript):
        await create_plan(brief, source, model=scripted(fn))


async def test_malformed_json_gets_one_retry(brief, source):
    m = scripted(lambda s, n, d: '{"nope": 1}' if s is Strategy and n == 1 else d)
    assert (await create_plan(brief, source, model=m)).passed
    assert m.calls.count(Strategy) == 2
    with pytest.raises(Exception, match="Strategy"):
        await create_plan(brief, source, model=scripted(lambda s, n, d: '{"nope": 1}' if s is Strategy else d))


async def test_llm_spend_cap_stops_the_run(brief, source, make_job, cfg, monkeypatch):
    cfg(llm_job_cap_usd=0.01)
    monkeypatch.setattr(governance, "price", lambda *a: 0.02)
    job = make_job()
    m = scripted(same)
    with pytest.raises(Exception, match="cap") as e:
        await create_plan(brief, source, job, m)
    assert isinstance(worker._root(e.value), budget.BudgetExceeded)
    assert len(m.calls) == 1
    with db.session() as s:
        assert budget.spent(s, job_id=job.id, kind="llm") == 0.02


# --- Higgsfield client against a fake server ---
def hf(handler):
    return Higgsfield(httpx.MockTransport(handler), backoff=0, poll=0)


async def test_submit_retries_with_the_same_idempotency_key():
    seen = []

    def h(r):
        seen.append(r.headers["idempotency-key"])
        if len(seen) == 1:
            raise httpx.ReadTimeout("lost")
        return httpx.Response(503) if len(seen) == 2 else httpx.Response(200, json={"request_id": "r1"})
    assert await hf(h).submit("m/t", {}, "k-1") == "r1"
    assert seen == ["k-1"] * 3


async def test_retry_after_is_honoured(monkeypatch):
    naps, n = [], []

    async def nap(s):
        naps.append(s)
    monkeypatch.setattr("shortforge.higgsfield.asyncio.sleep", nap)

    def h(r):
        n.append(1)
        return httpx.Response(429, headers={"retry-after": "7"}) if len(n) == 1 else httpx.Response(200, json={"usd": "0.094"})
    assert await hf(h).estimate("m/t", {}) == 0.094
    assert naps == [7.0]


@pytest.mark.parametrize("code", [400, 404, 422])
async def test_client_errors_are_not_retried(code):
    n = []

    def h(r):
        n.append(1)
        return httpx.Response(code)
    with pytest.raises(ProviderError):
        await hf(h).submit("m/t", {}, "k")
    assert len(n) == 1


@pytest.mark.parametrize("status", ["failed", "nsfw", "canceled"])
async def test_terminal_failures(status):
    states = iter(["queued", "in_progress", status])
    with pytest.raises(GenerationFailed):
        await hf(lambda r: httpx.Response(200, json={"status": next(states)})).wait("r")


async def test_generation_timeout(cfg):
    cfg(video_timeout_s=0.05)
    with pytest.raises(TimeoutError):
        await hf(lambda r: httpx.Response(200, json={"status": "queued"})).wait("r")


# --- worker ---
def test_same_shot_in_two_variants_is_one_purchase():
    a = Beat(caption="a", seconds=4, visual="generate", prompt="p")
    b = Beat(caption="different words", seconds=4, visual="generate", prompt="p")
    assert shot_key("j", a) == shot_key("j", b) != shot_key("other", a)


def _expire(job_id):
    with db.session() as s:
        s.get(db.Job, job_id).lease_until = db.now() - timedelta(seconds=1)


def _approve(job_id):
    with db.session() as s:
        j = s.get(db.Job, job_id)
        budget.reserve(s, j, j.plan["estimate_usd"])
        j.status = "approved"


def test_dead_workers_job_is_reclaimed_and_the_old_one_fenced_off(make_job):
    make_job(status="queued")
    a = worker.claim()
    assert worker.claim() is None
    _expire(a.id)
    b = worker.claim()
    assert b.id == a.id and b.lease_token != a.lease_token
    with pytest.raises(LeaseLost):
        save(a, status="done")


def test_poison_job_is_abandoned(make_job):
    j = make_job(status="queued")
    for _ in range(settings().max_attempts):
        assert worker.claim()
        _expire(j.id)
    assert worker.claim() is None
    with db.session() as s:
        assert s.get(db.Job, j.id).status == "failed"


async def test_crash_mid_render_never_pays_twice(make_job):
    class Crashy(MockHiggsfield):
        submits: list = []
        crash = True

        async def submit(self, e, p, key):
            self.submits.append(key)
            return await super().submit(e, p, key)

        async def download(self, url, dest):
            if self.crash and len(self.submits) >= 2:
                raise RuntimeError("worker killed")
            await super().download(url, dest)
    prov = Crashy()
    prov.submits = []
    j = make_job(status="queued")
    await worker.run_one(prov)
    _approve(j.id)
    await worker.run_one(prov)
    with db.session() as s:
        assert s.get(db.Job, j.id).status == "rendering"
    _expire(j.id)
    prov.crash = False
    await worker.run_one(prov)
    with db.session() as s:
        job = s.get(db.Job, j.id)
        assert job.status == "done"
        assert len(prov.submits) == len(set(prov.submits))
        assert budget.spent(s, job_id=j.id, kind="video") == pytest.approx(job.plan["estimate_usd"])
        assert s.scalar(select(func.count()).select_from(db.Cost).where(db.Cost.kind == "video")) == len(job.plan["shots"])


async def test_refused_shots_fall_back_and_job_is_partial(make_job):
    class Nsfw(MockHiggsfield):
        async def wait(self, rid):
            raise GenerationFailed("nsfw")
    j = make_job(status="queued")
    await worker.run_one(Nsfw())
    _approve(j.id)
    await worker.run_one(Nsfw())
    with db.session() as s:
        job = s.get(db.Job, j.id)
        assert job.status == "partial" and all(o["fallback_shots"] for o in job.outputs)
        assert budget.spent(s, job_id=j.id, kind="video") == 0  # refused work isn't charged


async def test_provider_rejection_fails_job_with_readable_error(make_job):
    class Broke(MockHiggsfield):
        async def estimate(self, e, p):
            raise ProviderError("Higgsfield rejected estimate: HTTP 403")
    j = make_job(status="queued")
    await worker.run_one(Broke())
    with db.session() as s:
        job = s.get(db.Job, j.id)
        assert job.status == "failed" and "403" in job.error


async def test_render_without_approval_is_refused(make_job):
    j = make_job(status="approved")  # e.g. a bad manual database edit
    await worker.run_one(MockHiggsfield())
    with db.session() as s:
        assert s.get(db.Job, j.id).status == "failed"


# --- HTTP end to end ---
@pytest.fixture
def client():
    from shortforge.api.app import app, bootstrap
    bootstrap()
    return TestClient(app, follow_redirects=False)


def _post(client, brief: dict, files=(), headers=KEY):
    return client.post("/v1/jobs", headers=headers,
                       files=[("brief", (None, json.dumps(brief))), *(("files", f) for f in files)])


BASE = {"brand": "Acme", "audience": "founders", "variants": 1, "target_seconds": 12, "rights_confirmed": True}
DESC = {**BASE, "source_kind": "description", "description": "Acme helps small teams ship faster."}


async def test_end_to_end_podcast(client, tmp_path):
    pod = tmp_path / "pod.mp3"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=220:d=20", str(pod)], check=True)
    r = _post(client, {**BASE, "source_kind": "podcast"}, [("pod.mp3", pod.read_bytes(), "audio/mpeg")])
    assert r.status_code == 202, r.text
    jid = r.json()["id"]
    await worker.run_one(MockHiggsfield())
    j = client.get(f"/v1/jobs/{jid}", headers=KEY).json()
    assert j["status"] == "awaiting_approval", j
    est = j["plan"]["estimate_usd"]
    assert est > 0
    assert client.post(f"/v1/jobs/{jid}/approve", headers=KEY, json={"max_usd": est - 0.01}).status_code == 422
    assert client.post(f"/v1/jobs/{jid}/approve", headers=KEY, json={"max_usd": est}).status_code == 200
    assert client.post(f"/v1/jobs/{jid}/approve", headers=KEY, json={"max_usd": est}).status_code == 409
    await worker.run_one(MockHiggsfield())
    j = client.get(f"/v1/jobs/{jid}", headers=KEY).json()
    assert j["status"] == "done", j
    assert j["cost_usd"]["by_flow"]["video.generate"] == pytest.approx(est)

    path, q = j["review_url"].split("/r/")[1].split("?")
    assert client.get(f"/r/{path}?{q}").status_code == 200
    assert client.get(f"/r/{path}?{q[:-1]}x").status_code == 403
    v = client.get(f"/r/{path}/media/0?{q}")
    (tmp_path / "o.mp4").write_bytes(v.content)
    info = await probe(tmp_path / "o.mp4")
    assert (info["width"], info["height"]) == (1080, 1920) and info["has_audio"]
    assert info["duration"] == pytest.approx(12, abs=0.6)

    r = client.post(f"/r/{path}/rate/0?{q}", data={"score": 5, "would_pay": "true", "email": "f@x.co"})
    assert r.status_code == 303
    ins = client.get("/v1/insights", headers=KEY).json()
    assert ins["would_pay_rate"] == 1.0 and ins["leads"][0]["email"] == "f@x.co"
    a = client.get("/v1/audit", headers=KEY).json()
    actions = {e["action"] for e in a["events"]}
    assert {"job.created", "plan.created", "job.approved", "shot.submit", "job.rendered",
                              "rating.added"} <= actions
    assert "f@x.co" not in json.dumps(a)


async def test_end_to_end_images(client, tmp_path):
    from PIL import Image
    Image.new("RGB", (400, 300), "red").save(tmp_path / "a.png")
    jid = _post(client, {**BASE, "source_kind": "images", "description": "A red box for small teams."},
                [("a.png", (tmp_path / "a.png").read_bytes(), "image/png")]).json()["id"]
    await worker.run_one(MockHiggsfield())
    j = client.get(f"/v1/jobs/{jid}", headers=KEY).json()
    assert j["status"] == "awaiting_approval" and j["plan"]["shots"][0]["visual"] == "image"
    client.post(f"/v1/jobs/{jid}/approve", headers=KEY, json={"max_usd": 99})
    await worker.run_one(MockHiggsfield())
    assert client.get(f"/v1/jobs/{jid}", headers=KEY).json()["status"] == "done"


async def test_private_url_is_refused(client):
    jid = _post(client, {**BASE, "source_kind": "url", "url": "http://169.254.169.254/"}).json()["id"]
    await worker.run_one(MockHiggsfield())
    j = client.get(f"/v1/jobs/{jid}", headers=KEY).json()
    assert j["status"] == "failed" and "URL refused" in j["error"]


def test_auth_and_tenant_isolation(client, make_job):
    assert _post(client, DESC, headers={}).status_code == 401
    assert _post(client, DESC, headers={"x-api-key": "wrong"}).status_code == 401
    other = make_job(status="awaiting_approval")  # belongs to another tenant
    assert client.get(f"/v1/jobs/{other.id}", headers=KEY).status_code == 404
    assert client.post(f"/v1/jobs/{other.id}/approve", headers=KEY, json={"max_usd": 1}).status_code == 404


def test_input_validation(client):
    assert _post(client, {**DESC, "variants": 99}).status_code == 422
    assert _post(client, {"nope": 1}).status_code == 422
    assert _post(client, {**BASE, "source_kind": "podcast"}).status_code == 422
    assert _post(client, {**BASE, "source_kind": "podcast"}, [("x.exe", b"MZ", "audio/mpeg")]).status_code == 415
    assert client.post("/v1/jobs", headers={**KEY, "content-length": "999999999999"}, content=b"x").status_code == 413


def test_job_limit_per_tenant(client):
    codes = [_post(client, DESC).status_code for _ in range(11)]
    assert codes == [202] * 10 + [429]


async def test_daily_budget_blocks_approval(client, cfg):
    cfg(tenant_daily_usd=0.01)
    jid = _post(client, DESC).json()["id"]
    await worker.run_one(MockHiggsfield())
    r = client.post(f"/v1/jobs/{jid}/approve", headers=KEY, json={"max_usd": 99})
    assert r.status_code == 402
    with db.session() as s:
        assert s.get(db.Job, jid).status == "awaiting_approval" and audit.verify(s)[0]


async def test_mcp_tools_never_include_spending():
    from shortforge.mcp_server import mcp
    names = {t.name for t in await mcp.list_tools()}
    assert names == {"create_short_campaign", "get_campaign", "get_swarm_layers", "list_campaigns", "get_insights"}


async def test_crash_after_submit_resends_identical_request(make_job):
    """Accepted by Higgsfield, then killed before we stored the id: only the same key and the
    same body make the retry free."""
    class Lost(MockHiggsfield):
        seen: list = []

        async def submit(self, e, p, key):
            self.seen.append((key, json.dumps(p, sort_keys=True)))
            if len(self.seen) == 1:
                raise RuntimeError("worker killed")
            return await super().submit(e, p, key)
    prov = Lost()
    prov.seen = []
    j = make_job(status="queued")
    await worker.run_one(prov)
    _approve(j.id)
    await worker.run_one(prov)
    _expire(j.id)
    await worker.run_one(prov)
    with db.session() as s:
        job = s.get(db.Job, j.id)
        keys = set(s.scalars(select(db.Shot.key).where(db.Shot.job_id == j.id)))
    assert job.status == "done"
    assert {k for k, _ in prov.seen} == keys and prov.seen.count(prov.seen[0]) == 2


async def test_producer_agent_reaches_our_mcp_server():
    from shortforge.agents.producer.agent import root_agent
    skills, tools = root_agent.tools
    try:
        assert {t.name for t in await tools.get_tools()} >= {"create_short_campaign", "get_insights"}
        assert await skills.get_tools()
    finally:
        await tools.close()


async def test_live_llm_path_through_an_openai_compatible_gateway(brief, source, make_job, cfg):
    """Real ADK LiteLlm client against a stub gateway: auth, JSON mode, cost booking, price lookup."""
    import threading
    import time

    import uvicorn
    from fastapi import FastAPI, Request
    from pydantic import SecretStr
    gw, seen = FastAPI(), []

    @gw.post("/chat/completions")
    async def chat(r: Request):
        body = await r.json()
        seen.append((r.headers["authorization"], body))
        user = "".join(m["content"] if isinstance(m["content"], str) else "".join(p["text"] for p in m["content"])
                       for m in body["messages"] if m["role"] == "user")
        name = json.dumps(body["response_format"])
        out = (MockLlm._strategy if "Strategy" in name else MockLlm._scripts if "ScriptSet" in name
               else MockLlm._critique)(user)
        return {"id": "x", "object": "chat.completion", "created": 1, "model": body["model"],
                "choices": [{"index": 0, "finish_reason": "stop",
                             "message": {"role": "assistant", "content": json.dumps(out)}}],
                "usage": {"prompt_tokens": 1_000, "completion_tokens": 500, "total_tokens": 1_500}}
    srv = uvicorn.Server(uvicorn.Config(gw, port=0, log_level="error"))
    threading.Thread(target=srv.run, daemon=True).start()
    while not srv.started:
        time.sleep(0.05)
    port = srv.servers[0].sockets[0].getsockname()[1]
    cfg(mode="live", gateway_url=f"http://127.0.0.1:{port}", gateway_key=SecretStr("sk-test"))
    job = make_job()
    p = await create_plan(brief, source, job)
    srv.should_exit = True
    assert p.passed and len(seen) == 3
    assert {a for a, _ in seen} == {"Bearer sk-test"} and seen[0][1]["model"] == "marketing-llm"
    with db.session() as s:
        rows = s.scalars(select(db.Cost).where(db.Cost.job_id == job.id)).all()
    assert len(rows) == 3 and all(r.usd > 0 for r in rows)
