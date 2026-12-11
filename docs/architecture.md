# Architecture

## System

```mermaid
flowchart TB
  subgraph clients [Clients]
    F[Founder: review link] ; O[Operator: console] ; M[Claude / Cursor: MCP]
  end
  F & O & M --> API[FastAPI]
  PL --> TP[Temporal] --> SW[Swarm worker x N]
  SW --> G
  SW --> PG
  API --> PG[(Postgres:<br/>jobs, limits, costs, audit)]
  PG --> PL[Planner x N] & R[Renderer x N]
  PL --> G[LiteLLM gateway] --> L[Gemini, then Claude]
  PL & R --> HF[Higgsfield API]
  API & PL & R --> D[(S3 storage)]
  PL & R -. traces .-> J[Jaeger or Langfuse]
  PL & R & API -. metrics .-> P[Prometheus, Grafana]
```

The API only records intent. The workers do everything slow, risky or costly. Either can be restarted at any time.

## The agent graph

```mermaid
flowchart LR
  S((start)) --> prepare --> strategist:::llm --> compose --> writer:::llm --> check
  check -->|ok| critic:::llm --> gate
  check -->|revise| compose
  gate -->|revise| compose
  gate -->|done| finish
  classDef llm fill:#ffe033,color:#000
```

Yellow steps call a model; the rest is ordinary code. A clean run is **3 LLM calls**. Failed checks go back to the writer *before* the critic runs. Revisions stop at 2: an unsafe script then fails the job, and a merely weak one goes to the approver with a warning.

## Decisions and evidence

| Decision | Evidence | Trade-off accepted |
|---|---|---|
| **ADK 2 workflow graph** rather than one large agent | ADK's docs recommend graphs where execution order must be predictable ([graphs](https://adk.dev/graphs/)) | Less flexible on unusual requests |
| **Approval is a database state**, not a paused agent | People take days to decide, and a pod won't live that long | Two stages instead of one graph |
| **Higgsfield REST**, not its MCP server | REST has [idempotency keys](https://docs.higgsfield.ai/docs/concepts/idempotency) and an [estimate endpoint](https://docs.higgsfield.ai/docs/concepts/billing-and-retention). Its MCP needs a browser sign-in, which a worker can't do | We maintain a small client |
| **Own MCP server, without an approve tool** | Lets other agents plan campaigns while a person keeps control of the money | Approval needs the console |
| **LiteLLM gateway in its own container** | Failover in config; provider keys in one place. ADK caps the LiteLLM library below 1.106.3, and a container isn't bound by that | One more service |
| **Gateway response cache off** | A JSON-repair retry sends the same prompt and would get the same broken answer | No savings on exact repeats. Static prompts come first so provider prompt caching can still work |
| **Skills chosen by code** in the graph | ADK's [SkillToolset](https://adk.dev/skills/) has the model find skills, which adds calls. The graph already knows which it needs. The chat agent does use SkillToolset | New skills need one line of code |
| **Postgres as the queue** | `SKIP LOCKED` gives safe claims, and jobs, costs and audit commit together | Not for thousands of jobs a second, but rendering is the limit long before |
| **Temporal for swarms**, Postgres queue for the rest | Temporal moves agents off a dead machine by itself; see [swarm](swarm.md). Rendering already worked, so it stayed | Two ways of running work |
| **SeaweedFS for local S3** | MinIO, the usual choice, is [archived](https://github.com/minio/minio). Any S3 service works in production | A less familiar name |
| **ADK resumable sessions** | Tested: after a crash in the third AI step, only that step ran again | AI transcripts are stored, so they're erased on a schedule |
| **Operator CLI**, not an admin API | Nothing for the internet to attack | Needs cluster access |
| **Podcast footage before AI video** | Clips are free and authentic | Clips need usable footage |
| **Hook variants share body shots** | Keys derive from shot content, so a shared shot is bought once. Mock demo: 6 shots, 3 paid | Variants look alike after the hook, which is what an A/B test wants |
| **Captions drawn with Pillow** | Works on any ffmpeg, and user text never reaches ffmpeg's filter syntax | No animated captions yet |

**On "viral":** we found no strong independent evidence for popular hook statistics, mostly vendor blogs and anecdotes. So the hook rules here are starting hypotheses, and `/v1/insights` collects the real ratings to replace them.

## Security

| Threat | Defence |
|---|---|
| Prompt injection from pages or podcasts | No tools on those agents; schema-checked output; code checks; human approval |
| SSRF through a submitted URL | Public IPs only, pinned after DNS lookup, rechecked on each redirect. On Kubernetes a network policy also blocks private ranges |
| Malicious media | ffmpeg limited to known formats and local files; images re-encoded, which also strips GPS data |
| Stolen database | API keys stored as hashes |
| Leaked or guessed review link | Signed, expires, reveals one job only, no referrer, ratings capped |
| Tampered audit log | HMAC chain; heads also go to the log stream so a truncated table is detectable |
| Cross-tenant access | Ownership check on every job; unknown and forbidden look identical |
| Container escape | Non-root, read-only filesystem, no capabilities; Kubernetes enforces its `restricted` policy |
| Stolen AI-agent key | Can't approve spending; can be revoked or set to expire |
| Key guessing, floods | Rate limits shared by all replicas |
| File built to exhaust the server | CPU, disk and resolution limits on ffmpeg |

## Failure handling

| Failure | Result |
|---|---|
| Worker dies | Lease expires in 60s and another resumes. Finished shots are reused |
| Old worker wakes up | Its lease token no longer matches, so its writes are refused |
| Higgsfield 5xx or timeout | Retried with the same idempotency key; if it stays down, the job waits |
| Higgsfield key or balance problem | Job waits and an alert fires |
| Video still generating after 15 minutes | Job waits; after 2 hours its cost is booked and a plain card used |
| Media storage down | Job waits; nothing already bought is bought again |
| Higgsfield 429 | Waits as told by `Retry-After` |
| Shot refused (`nsfw`) or failed | Not charged. One softer retry, then a plain card; job marked `partial` |
| Model returns bad JSON | One retry, then the job retries |
| Job crashes three times | Marked failed, audited, counted towards an alert |
