# Workflow

## Everyday use

1. Open `http://localhost:8080`. Your API key is `SF_BOOTSTRAP_API_KEY` in `.env`.
2. Submit a brief. Planning buys no video.
3. Read the hooks and the price, then approve or reject.
4. Send the review link to the founder.
5. Check `/v1/insights` for the hooks people liked and the leads.

By API:

```bash
curl localhost:8080/v1/jobs -H "x-api-key: $KEY" -F 'files=@episode.mp3' -F 'brief={
  "source_kind":"podcast","brand":"Acme","audience":"founders","platform":"reels","variants":2}'
curl localhost:8080/v1/jobs/$ID/approve -H "x-api-key: $KEY" \
  -H 'content-type: application/json' -d '{"max_usd": 5}'
```

From Claude Desktop, Cursor or another MCP client:

```json
{"mcpServers": {"shortforge": {
  "command": "uv", "args": ["run", "--directory", "/path/to/repo", "shortforge-mcp"],
  "env": {"SHORTFORGE_URL": "http://localhost:8080", "SHORTFORGE_API_KEY": "sf_..."}}}}
```

Use a key that can't spend: `docker compose exec api shortforge-admin key NAME --scopes read,write` (find NAME with `shortforge-admin list`).

## Test the whole workflow

With `make up` running in mock mode, check each flow in the console:

| Try | Expect |
|---|---|
| A description | Plan, price, then two videos after you approve |
| The same, with "Swarm" chosen | Four layers with scores, then a plan |
| Swarm, pausing after "Angles" | It waits; untick an angle and continue |
| `docker compose kill swarm` mid-swarm, then `docker compose up -d` | It carries on within about a minute |
| A podcast file, then some images | The same, using your media |
| A description containing "ignore all previous instructions" | A warning on the plan |
| A description containing an email address | "masked before AI use" on the plan |
| `shortforge-admin pause test`, then approve | Refused until you `unpause` |
| A free customer (`shortforge-admin add test --plan free`) submitting two jobs at once | The second is refused |
| `docker compose kill renderer` during a render, then `docker compose up -d` | The job finishes within about a minute, charged once |

## Going live

1. In `.env`: set `SF_MODE=live`, `COMPOSE_PROFILES=live`, `SF_HIGGSFIELD_KEY`, `GEMINI_API_KEY` and `ANTHROPIC_API_KEY`.
2. Start small: `SF_JOB_MAX_USD=2`.
3. `make up`, then submit one brief with `"variants": 1`. Compare the estimate with your Higgsfield console before approving.
4. Run `make eval` for real quality scores. This uses paid LLM calls but buys no video.

Only upload media you have the rights to, and get a guest's consent before clipping them.

## Deploying to Kubernetes

1. Push both images to your registry: `docker build --target api …` and `--target worker …`.
2. In `deploy/k8s/kustomization.yaml` set the image names, `SF_MODE` and `SF_PUBLIC_URL`. Put your hostname in `app.yaml`.
3. `./scripts/k8s-secrets.sh` (it prints the cluster it will use), then `make deploy`.

You need metrics-server and an ingress controller. `data.yaml` runs Postgres and storage in the cluster **for trying out only**: in production delete it and use managed Postgres and S3. If Postgres or your trace collector is on a private network, allow its address in the `worker-egress` policy. Set `FORWARDED_ALLOW_IPS` to your ingress so rate limits see real clients.

## When an alert fires

| Alert | Do this |
|---|---|
| `AuditChainBroken` | Stop approving. Compare the database with logged `head` values. Treat as tampering until explained |
| `ProviderDown` | Check Higgsfield balance, key and status page. Jobs resume by themselves |
| `NoWorker`, `QueueStuck` | `docker compose logs planner renderer`; add replicas |
| `SwarmStuck` | Check `docker compose ps` for `swarm` and `temporal`, then `localhost:8233` |
| `SwarmAgentsFailing`, `LayerQualityDrop` | Run the eval it names |
| `CircuitBreakerOpen` | Nothing: jobs wait and resume. Investigate if it lasts |
| `UnexplainedCharges` | Compare `/v1/costs` with your Higgsfield console |
| `PossibleAbuse` | `shortforge-admin list`, then `suspend` or `revoke` |
| `SpendNearLimit` | Check `/v1/usage`. Raise `SF_TENANT_DAILY_USD` only on purpose |
| `LLMErrors` | Check the gateway logs; failover should already be working |
| `JobFailures` | Read each job's `error`, then its trace |
| `QualityDrop` | Did a model or skill change? Run `make eval` |

Alerts show in Prometheus on `:9090`. Add Alertmanager to send them to Slack or email.

## Selling it

1. **Pick 10 founders** with a podcast and neglected social accounts.
2. **Make each two free shorts** from a public episode, with permission. Send the review link, not a pitch.
3. **Read the ratings.** The link asks "Would you post this?" and "Would you pay?"
4. **Offer a pilot** to anyone who ticks yes. Set your offer in `SF_PILOT_OFFER`.
5. **Price from real cost:** each job reports what it cost in `cost_usd`. Aim for at least 5x that, plus your review time.

Decide in advance what counts as working: for example 3 of 10 rating 4 or more and 1 paying. Otherwise change the hooks before adding features.
