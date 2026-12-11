# Agent swarm

Solo mode uses three agents in sequence. **Swarm mode** launches many that work in parallel, compete, and are judged by a panel. Choose it per campaign with `"mode": "swarm"`.

```mermaid
flowchart LR
  I[Intake] --> R[Research<br/>4 agents] --> S[Strategy<br/>3 agents] --> W[Writing<br/>up to 6] --> V[Review<br/>3 judges per draft] --> T[Tournament<br/>code picks winners] --> P{{Price and<br/>your approval}} --> X[Render]
  K[(Shared knowledge)] <-.-> R & S
```

## Who does what

| Part | Tool | Job |
|---|---|---|
| Orchestrator | [Temporal](https://temporal.io) (MIT licence) | Spreads agents across machines, retries, survives crashes |
| Agents | Google ADK | The thinking; each review panel runs in parallel inside one worker |
| Shared memory | Postgres | Findings and cached answers |

**Why Temporal?** [DBOS](https://docs.dbos.dev/production/workflow-recovery) is lighter, but to move work off a dead machine automatically it needs a separate coordinator. Temporal does that itself, and its dashboard at `localhost:8233` shows every swarm. It uses about 107 MB of memory here.

## Layers

Each layer is one row in [`layers.py`](../src/shortforge/swarm/layers.py) and can be measured, limited, paused and tested alone.

| Layer | Quality score | Passes if |
|---|---|---|
| Research | Share of findings that really are quotes from the source | Half the agents succeed, score 0.5 |
| Strategy | How different the pitches are | A third succeed, score 0.34 |
| Writing | Drafts that pass every safety and fact check | Half succeed, score 0.5 |
| Review | Average of the judges' scores | Half succeed |

One failing agent doesn't sink the job. A failing layer does, before anyone pays for the next.

| To do this to a layer | Use |
|---|---|
| **Measure it** | `GET /v1/jobs/{id}/layers`: score, time, parallel speed-up, cost, each agent's output |
| **Evaluate it alone** | `uv run python evals/layers.py writing` |
| **Put a person in the loop** | `"pause_after": ["strategy"]`, then continue, drop some outputs, or stop, in the console |
| **Trace and log it** | Each agent has a trace id; logs carry the job id |
| **Get alerted** | `SwarmStuck`, `SwarmAgentsFailing`, `LayerQualityDrop` |

## Staying in control

| Limit | Default |
|---|---|
| Agents at once, per job | 8 (Pro plan) |
| Agents at once, per worker | 8, `SF_SWARM_PER_WORKER` |
| AI calls at once, whole cluster | 16, `SF_LLM_CONCURRENCY` |
| AI spend per job | $0.50; stops the whole swarm |
| Emergency stop | `shortforge-admin pause "reason"` |

Scale out with `docker compose up -d --scale swarm=3`.

## Shared knowledge

- **Cached research.** If several agents need the same answer, one works it out and the rest wait. A second campaign for the same brand and source reuses it free. Answers containing invented quotes are never cached.
- **Findings board.** Facts found in one campaign become background for the brand's later ones, along with that brand's hooks people rated 4 or more.

Outside material is screened before it's stored, so one poisoned page can't reach future campaigns. Nothing is shared between customers, and entries expire after 30 days. Erasing a job erases what it taught. Search matches words; past a few thousand findings per brand, move to pgvector.

Temporal only ever sees job ids, counts and error types. Customer content stays in our database, where it can be erased.

## What it costs

| | Solo | Swarm, 2 variants |
|---|---|---|
| AI calls | 3 | about 23 |
| Video cost | same | same |

Swarm mode pays for choice. **Whether it makes better videos isn't known yet**: that needs live AI. Compare ratings in `/v1/insights` before making it your default.

## Tested

| Test | Result |
|---|---|
| One of two workers killed with 6 swarms running | 90 agent tasks, 6 restarted on the other worker, none failed |
| Parallelism, with AI calls simulated at half a second | 4 agents finished 3.9x faster than one after another |
| Each layer sabotaged in turn | Its own evaluation caught it |

A task finished before a crash is never repeated. One caught mid-call is, so a crash can cost a few repeated AI calls.
