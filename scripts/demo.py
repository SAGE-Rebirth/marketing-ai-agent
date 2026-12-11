"""Submit a sample campaign and print its review link. Refuses to approve real spend.

    uv run python scripts/demo.py [--swarm]
"""
import json
import sys
import time
from pathlib import Path

import httpx

env = dict(ln.split("=", 1) for ln in Path(".env").read_text().splitlines() if "=" in ln and ln[0] != "#")
c = httpx.Client(base_url="http://localhost:8080", headers={"x-api-key": env["SF_BOOTSTRAP_API_KEY"]}, timeout=30)
live = c.get("/healthz").json()["mode"] == "live"
brief = {"source_kind": "description", "brand": "Tidy", "audience": "founders of two-person startups",
         "description": "Tidy turns messy support inboxes into a to-do list. Founders told us they "
                        "stopped dreading Mondays.", "variants": 2, "target_seconds": 12, "mode": "swarm" if "--swarm" in sys.argv else "solo"}


def wait(jid: str, states: tuple) -> dict:
    for _ in range(900):
        j = c.get(f"/v1/jobs/{jid}").raise_for_status().json()
        if j["status"] in (*states, "failed"):
            return j
        time.sleep(1)
    sys.exit("timed out")


jid = c.post("/v1/jobs", files={"brief": (None, json.dumps(brief))}).raise_for_status().json()["id"]
j = wait(jid, ("awaiting_approval",))
if j["status"] == "failed":
    sys.exit(f"planning failed: {j['error']}")
print(f"Planned {len(j['plan']['shorts'])} variants, estimate ${j['plan']['estimate_usd']:.2f}")
if brief["mode"] == "swarm":
    for x in c.get(f"/v1/jobs/{jid}/layers").json()["layers"]:
        print(f"  {x['layer']:<9} {x['status']:<6} quality {x['score']}  agents {x.get('succeeded', 1)}/{x.get('agents', 1)}"
              f"  from cache {x.get('from_cache', 0)}")
if live:
    sys.exit("Live mode: approve it yourself at http://localhost:8080")
c.post(f"/v1/jobs/{jid}/approve", json={"max_usd": j["plan"]["estimate_usd"]}).raise_for_status()
j = wait(jid, ("done", "partial"))
print(f"{j['status']}: {j.get('review_url') or j['error']}")
sys.exit(j["status"] == "failed")
