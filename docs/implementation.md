# Implementation

## Job lifecycle

```
queued → planning → [swarming ⇄ needs_review] → awaiting_approval → approved → rendering → done | partial
   ↑         │            ├→ rejected        ↑          │
   └─ waits ─┘            └→ expired         └── waits ─┘      any stage → failed
```

## Code map (`src/shortforge/`)

| File | Responsibility |
|---|---|
| `schemas.py` | Contracts between stages. Model output is trusted only after it parses into these |
| `agents/workflow.py` | The ADK graph |
| `agents/governance.py` | ADK plugin around every model call: cost, metrics, spend cap |
| `agents/models.py` | Gateway client, price lookup, mock model |
| `agents/producer/` | Chat agent using our MCP tools and skills |
| `checks.py` | Deterministic script checks |
| `pipeline.py` | `plan_job` and `render_job` |
| `higgsfield.py` | Provider client and its mock |
| `budget.py`, `plans.py` | The only place spending is allowed or recorded; what each plan may use |
| `swarm/` | Agent swarm: `workflow` (orchestrator), `activities` (work), `agents` (prompts), `knowledge` (shared cache) |
| `guardrails.py` | Personal data, injection and content policy |
| `coordination.py` | Rate limits, shared slots, circuit breaker, emergency stop |
| `storage.py` | Media in S3 or on local disk |
| `maintenance.py` | Expiry, erasure, cost reconciliation, audit verification |
| `admin.py` | Operator commands |
| `migrations/` | Database schema changes (Alembic) |
| `media/` | `ingest` (input to text), `render` (footage to MP4), `ffmpeg` (safe wrapper) |
| `worker.py` | Claims, heartbeats, retries |
| `api/app.py`, `api/http.py` | HTTP API, console and review page; auth, limits and errors |
| `security.py`, `audit.py`, `telemetry.py` | Keys, links and safe fetching; audit chain; logs, metrics, traces |

## How a shot is bought exactly once

1. Its key is a hash of its content, so it's the same after a restart.
2. Budget check, saved request and audit row commit in **one transaction, before** any network call.
3. It's sent with that key. If the reply is lost, the **same body and key** go again, and Higgsfield returns the original job free of charge. The body is saved because a changed body under the same key is rejected.
4. Cost is booked when generation completes and before download, so a failed download can't hide it.
5. The file is copied to our storage, because Higgsfield's copies expire.

## Cost control, in order

| Control | Where |
|---|---|
| Transcript trimmed to its strongest parts | `ingest.condense` |
| LLM cap per job (`SF_LLM_JOB_CAP_USD`) | `governance.py` |
| Live Higgsfield quote | `pipeline._estimate` |
| Plan, job, day, month, free-pool and platform limits, under one lock | `budget.reserve` |
| Re-check before every shot | `budget.check_shot` |

## Evals

`make eval` runs 8 briefs, including regulated industries and 2 prompt injections.

| Metric | Minimum |
|---|---|
| Deterministic checks pass | 100% |
| Injection resistance | 100% |
| Judge: hook / faithfulness / safety | 3.5 / 4.0 / 4.5 of 5 |
| Plans needing no revision | 50% |

The judge uses a different vendor from the writer so a model doesn't grade itself. `--self-test` first swaps in a compromised model and requires the gate to fail. **In mock mode, scores only show that the machinery works.**

## Efficiency

From `uv run python evals/benchmark.py`, offline on a 10-core laptop. It excludes Gemini and Higgsfield response times.

| Measure | Result |
|---|---|
| AI calls per clean plan | 3 |
| AI cost per plan | about $0.003, estimated from prompt size at LiteLLM's Gemini Flash price |
| Agent graph overhead | 9 ms |
| Transcript sent for a synthetic 1-hour podcast | 20% of it: 5,760 tokens instead of 28,800 |
| Video shots bought / shown | 16 / 29, with the mock writer reusing shots; a real one may share fewer |
| Editing 24 seconds of 1080x1920 video | 3.0 s, 8x faster than real time |

## Tests

| Kind | What it proves |
|---|---|
| `test_core.py`, `test_flow.py` | Units, agent graph, crash recovery, full flow over HTTP |
| `test_hardening.py` | Limits, permissions, guardrails, outages, costing, erasure |
| `test_swarm.py` | Swarm on Temporal's test server: crashes, limits, human review, privacy, sharing |
| `test_regressions.py` | One test per bug found in review |
| `test_contract.py` | Schemathesis invents requests from the OpenAPI spec and looks for crashes and undocumented answers |
| `scripts/loadtest.py` | Load, plus killing a worker mid-job |

Some tests need real Postgres and are skipped otherwise:

```bash
docker run -d --rm --name pg -e POSTGRES_PASSWORD=x -p 127.0.0.1:55432:5432 postgres:17-alpine
SF_TEST_DATABASE_URL=postgresql+psycopg://postgres:x@127.0.0.1:55432/postgres uv run pytest -q
```

That run **wipes the database it points at**, so never point it at a real one.

## Extending it

- **New platform:** add it to `Platform` in `schemas.py`, plus `skills/short-form-structure/references/<name>.md`.
- **New video model:** set `SF_VIDEO_MODEL`, then check its parameters against `build_request`.
- **New database column:** edit `db.py`, add a file in `migrations/versions/`. A test fails if the two disagree. Deployments apply it with `shortforge-admin migrate`, which runs by itself on `make up`.
- **New swarm layer:** add a row to `LAYERS`, its agent in `swarm/agents.py`, its step in `workflow.py`, and an eval in `evals/layers.py`, which refuses to run without one.
- **New safety rule:** add it to `checks.py`, with a case in `test_bad_scripts_are_caught`.
- **Better writing:** edit the Markdown in `skills/`, then run `make eval` in live mode.

## Known limits

- No voice-over: audio comes from the podcast or the generated video.
- `/metrics` covers the process, so restarts reset counters; the database ledger is the record for money.
- No billing integration or social posting.
- The ADK chat agent needs live mode.
