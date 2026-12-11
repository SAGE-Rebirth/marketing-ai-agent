# Running in production

## Plans and limits

| | Free | Pro | Ceiling for everyone (`.env`) |
|---|---|---|---|
| Jobs a month | 3 | 100 | |
| Jobs at once | 1 | 10 | |
| Hook variants / seconds | 2 / 15 | 4 / 60 | |
| Requests a minute | 60 | 300 | |
| Upload size | 50 MB | 300 MB | `SF_MAX_UPLOAD_MB` |
| Video spend per job | $2 | $15 | `SF_JOB_MAX_USD` |
| Spend per day / month | $2 / $4 | $50 / $400 | `SF_TENANT_DAILY_USD` |
| AI spend per job | $0.05 | $0.50 | `SF_LLM_JOB_CAP_USD` |
| Watermark | yes | no | |
| Agent swarms | no | yes, 8 agents a job | |

The lower number always wins. Two limits cover everyone together: **`SF_FREE_POOL_DAILY_USD`** ($5) caps what all free users can cost you in a day, and **`SF_PLATFORM_DAILY_USD`** ($100) caps approved spending overall. Jobs that fail don't use up a customer's monthly jobs. Plans live in [`plans.py`](../src/shortforge/plans.py); their numbers are starting points, so set them from your real costs.

## Guardrails

| When | Guardrail | What happens |
|---|---|---|
| Submit | Prohibited categories, rights confirmation, size and type | Refused |
| Before AI | Emails, phones, cards, ID numbers and secrets | Masked; approver told |
| Before AI | Text that instructs the AI | Approver warned, or job refused with `SF_INJECTION_ACTION=block` |
| During AI | Spend cap, 12-call limit, timeouts | Job stops |
| After AI | Invented numbers or quotes, banned claims, personal data, unsafe video prompts | Rewritten up to twice, then refused |
| Before buying | Person approves; limits re-checked for every shot | Not bought |
| Any time | `shortforge-admin pause "reason"` | **Emergency stop** for new jobs, approvals and purchases |

Pattern matching catches the obvious cases. Higgsfield's moderation and the person approving are the other layers.

## Distributed design

| Need | How |
|---|---|
| Scale AI and video work apart | `planner`, `swarm` and `renderer` workers |
| Run agents in parallel across machines | Temporal; see [swarm](swarm.md) |
| Share media between machines | S3-compatible storage; workers keep only scratch files |
| Fair use | Next job goes to the customer with the least running |
| One Higgsfield account, many workers | Cluster-wide concurrency slots |
| Higgsfield, AI or storage outage | Circuit breaker; jobs wait up to 24 hours instead of failing |
| Crash while planning | ADK resumes from the last finished step, so AI calls aren't repeated |
| Crash while rendering | Lease expires; another worker reuses the shots already bought |
| Limits that hold across replicas | Counters and locks in Postgres |

It's all in Postgres, with no Redis, because this load doesn't need a second datastore.

**Measured** on one laptop with 2 renderers (`scripts/loadtest.py`): 4,000 requests at 328 a second, 95% under 209 ms, no errors. A renderer killed mid-job: all 12 jobs finished, each charged exactly its quote.

## Costs by flow

`GET /v1/jobs/{id}/costs` shows each cent of a job, next to its quote. `GET /v1/costs?by=flow|kind|job|day` covers the month.

| Flow | Meaning |
|---|---|
| `plan.ingest` | Server time reading or transcribing the source |
| `plan.strategist`, `plan.writer`, `plan.critic` | AI calls |
| `swarm.research`, `.strategy`, `.writing`, `.review` | AI calls, by swarm layer |
| `video.generate` | Higgsfield |
| `video.unconfirmed` | Timed out after 2 hours; may have been charged, so counted |
| `video.reconciled` | Charged for a job that failed; found and booked afterwards |
| `render.compute` | Server time editing, at `SF_COMPUTE_USD_PER_HOUR` |

## API keys and audit

Each key has permissions: `read`, `write`, `approve`. **Give AI agents `read,write` only.** The API then refuses any attempt by them to spend.

Every action records who did it (by key), and the database itself refuses edits or deletes to the audit log. Each request id follows a job from API log to worker log to audit. Ship events elsewhere with `GET /v1/audit?format=ndjson`.

## Operator commands

Run with `docker compose exec api shortforge-admin …`

| Command | Does |
|---|---|
| `add acme --plan free` | New customer; prints their key once |
| `plan acme pro` | Change plan |
| `key acme --scopes read,write --days 90` | Key for an AI agent |
| `revoke KEY_ID`, `suspend acme`, `resume acme` | Cut off or restore access |
| `pause "reason"`, `unpause` | Emergency stop |
| `list`, `costs --by tenant`, `verify-audit` | Reports |

## Privacy

Media and AI transcripts are erased after `SF_RETENTION_DAYS` (30). `DELETE /v1/jobs/{id}` erases a job on request, including reviewers' emails. Cost and audit rows stay, and hold no content.

## Not covered yet

- **Backups.** Use a managed Postgres with point-in-time recovery.
- **High availability for Postgres.** It's the one component everything needs.
- **Self-service signup and billing.** You create customers with the command above.
- **Alert delivery.** Alerts appear on `:9093`; add Slack in `deploy/monitoring/alertmanager.yml`.
- **CI**, left out on purpose for now.
