# Security

Last reviewed 11 December 2026. Every fixed bug has a test in [`test_regressions.py`](../tests/test_regressions.py).

## What protects the API

| Threat | Defence | Code |
|---|---|---|
| No key, or a stolen one | Every `/v1` route needs a key; stored as a hash; can expire or be revoked; guessing is slowed | `api/http.py` |
| An AI agent spending money | Approving needs the `approve` permission, which agents' keys don't have | `api/http.py` |
| One customer reading another's data | Every lookup checks ownership; a wrong id and someone else's id both answer 404 | `own()` in `api/app.py` |
| Flooding | Limits per customer, per address and per upload | `api/http.py` |
| A URL that points into our network | Address checked on every redirect, then pinned; 10-minute limit | `security.py` |
| A hostile media file | Only known formats; no playlists; CPU and disk limits | `media/` |
| Text that instructs the AI | Agents have no tools; text can't close its own tag; a person approves | `agents/workflow.py` |
| Altering history | Audit rows are chained by HMAC; the app's database login can only add rows, and can't change tables or triggers | `audit.py`, `_limit_app()` in `db.py` |

## What protects data between services

| Link | Protection |
|---|---|
| Customer data (Postgres, S3, Temporal) | Own network with no internet; monitoring and the AI gateway can't reach it |
| App and Postgres | `shortforge_app`, a login that can't alter tables or history. Only the run-once `migrate` step uses the owner's login |
| App and Temporal | Temporal has its own database login, which can't open ours. It only sees job ids |
| App and traces | Prompts and answers are left out of spans |
| App and AI providers | Through the gateway, the only holder of provider keys; personal data masked first |
| Workers | Don't receive the bootstrap key |

## Known gaps, worst first

Fix the first three before real customers.

| Gap | Why it matters | Fix |
|---|---|---|
| No encryption between services | Fine on one machine, not across machines | TLS from managed Postgres, S3 and Temporal Cloud |
| No backups | Losing the disk loses everything | Managed Postgres with point-in-time recovery |
| The bootstrap key can do everything and never expires. Changing it makes a second customer and leaves the old key working | One leak exposes the account | Issue scoped keys with `shortforge-admin key`, then `revoke` the bootstrap key |
| App containers use the gateway's master key | It can also change gateway settings | LiteLLM virtual keys (needs a database) |
| SeaweedFS's internal ports have no login | Any *app* container can bypass the S3 keys | A managed bucket |
| Temporal's and Jaeger's pages have no login | Anyone on this machine can open them | Put a login proxy in front before sharing the machine |
| A review link can't be revoked alone | Anyone holding it can watch for 14 days | Delete the job, or wait |
| Images go to Higgsfield for a quote before approval | They leave our systems earlier than people may expect | Say so in the upload form |
