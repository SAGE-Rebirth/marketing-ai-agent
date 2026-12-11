# ShortForge

**A marketing agent that turns a podcast, images, an idea or a link into captioned vertical shorts, and never spends money without a person's approval.**

Built on Google's [ADK](https://adk.dev) with [Higgsfield](https://higgsfield.ai) for video. You get several versions of each short with different opening lines, plus a private link where a founder can watch, rate and say "I'd pay for this".

```mermaid
flowchart LR
  I[Podcast, images,<br/>idea or URL] --> A[ADK agents<br/>strategy, script, critique]
  A --> E[Live price<br/>estimate]
  E --> H{{Person<br/>approves}}
  H --> V[Higgsfield shots<br/>+ ffmpeg edit]
  V --> R[Review link:<br/>watch, rate, buy]
```

Campaigns can also run as an **[agent swarm](docs/swarm.md)**: agents research, pitch, write and judge in parallel across machines, sharing what they learn.

## Try it in two commands

Needs Docker and [uv](https://docs.astral.sh/uv/). No API keys: mock mode fakes the AI calls and costs nothing.

```bash
make up      # app on :8080, Grafana on :3000, traces on :16686, swarms on :8233
make demo    # makes two real MP4s and prints a review link
uv run python scripts/demo.py --swarm   # the same, with an agent swarm
```

Mock videos are coloured backgrounds with real captions and editing. To make real ones, see [going live](docs/workflow.md#going-live).

## Why it's built this way

| Risk with AI agents | What ShortForge does | Proof |
|---|---|---|
| Runaway spend | Quotes the provider's own price, waits for approval, caps every job, customer and day, and has an emergency stop | Parallel-approval tests on Postgres |
| Paying twice after a crash | Saves each request before sending it, with an idempotency key | `kill -9` mid-render: 3 shots, 3 charges, job finished |
| Invented claims | Code checks every number and quote against the source before a person sees it | One test per defect |
| Prompt injection | Agents that read outside text have no tools; an AI's API key can't approve spending | Attack cases in the evals |
| Provider outage | Jobs wait and resume instead of failing | Circuit-breaker and storage-outage tests |
| Free users running up bills | Monthly jobs, watermark, and one daily cap for all free users | Free-pool test |
| Waste | 3 AI calls per plan; trims long transcripts by 80%; buys a shared shot once | [Benchmarks](docs/implementation.md#efficiency) |
| Quality slipping unnoticed | Evals judged by a different vendor's model, with a self-test proving the gate can fail | `make eval` |
| "What happened?" | Traces, cost ledger, tamper-evident audit log, 18 alerts | Grafana and `/v1/audit` |

## Where to find things

| Looking for | Where |
|---|---|
| **Agents** (ADK 2 workflow graph) | [`agents/workflow.py`](src/shortforge/agents/workflow.py) |
| **Agent swarm** (Temporal orchestrator, shared knowledge) | [`swarm/`](src/shortforge/swarm) |
| **Skills** (writing know-how, loaded per step) | [`skills/`](src/shortforge/skills) |
| **Guardrails** | [`guardrails.py`](src/shortforge/guardrails.py), [`checks.py`](src/shortforge/checks.py), [`agents/governance.py`](src/shortforge/agents/governance.py) |
| **Evals** | [`evals/`](evals) |
| **MCP server** (use it from Claude or Cursor) | [`mcp_server.py`](src/shortforge/mcp_server.py) |
| **LLM gateway** (failover, key isolation) | [`deploy/k8s/litellm.yaml`](deploy/k8s/litellm.yaml) |
| **Cost control and plans** | [`budget.py`](src/shortforge/budget.py), [`plans.py`](src/shortforge/plans.py) |
| **Distributed coordination** | [`coordination.py`](src/shortforge/coordination.py) |
| **API tests** (fuzzed from the OpenAPI spec) | [`tests/test_contract.py`](tests/test_contract.py) |
| **Audit log** | [`audit.py`](src/shortforge/audit.py) |
| **Monitoring and alerts** | [`deploy/monitoring/`](deploy/monitoring) |
| **Kubernetes** | [`deploy/k8s/`](deploy/k8s) |

## Contributing

| Command | Does |
|---|---|
| `make test` | Lint, types and tests (needs `ffmpeg`) |
| `make eval` | Quality gate; run after any prompt, skill or model change |
| `make deploy` | Deploy to your current Kubernetes context |
| `make down` | Stop; data is kept |
| `make clean` | Remove containers, images and volumes; all data is deleted |

Keep two rules. **Control flow is code, creativity is the model's:** if a step can be a function, don't make it a prompt. **Only people approve spending:** never expose approval as a tool.

Read next: [Architecture](docs/architecture.md) (design and evidence), [Implementation](docs/implementation.md) (how the code works), [Workflow](docs/workflow.md) (run, go live, sell), [Swarm](docs/swarm.md) (parallel agents), [Production](docs/production.md) (limits, guardrails, scaling, costs), [Security](docs/security.md) (protections and known gaps).

## Status

v0.3. Tested in mock mode on Docker Compose and Kubernetes. **It has not yet made a paid Higgsfield or Gemini call**, so creative quality is unmeasured. Nobody can promise "viral"; ShortForge tests different hooks and records which ones people rate highest.
