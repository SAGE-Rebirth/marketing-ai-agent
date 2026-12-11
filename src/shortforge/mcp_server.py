"""MCP server (stdio): lets Claude, Cursor or any MCP client use ShortForge.

It is a thin client of the HTTP API, so auth, budgets and audit apply unchanged. Give it a key with
only the read and write scopes: there is no approve tool here, and such a key can't approve by any
other route either. A model may plan and propose, but only a person spends money.

Env: SHORTFORGE_URL, SHORTFORGE_API_KEY
"""
import json
import os
from typing import Literal

import httpx
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("shortforge", instructions=(
    "Plan vertical marketing shorts. create_short_campaign starts planning; poll get_campaign. "
    "When status is awaiting_approval, tell the user the estimate and that they must approve it "
    "in the ShortForge console. You cannot approve spending."))


async def _api(method: str, path: str, **kw):
    async with httpx.AsyncClient(
            base_url=os.environ.get("SHORTFORGE_URL", "http://localhost:8080"), timeout=30,
            headers={"x-api-key": os.environ.get("SHORTFORGE_API_KEY", "")}) as c:
        r = await c.request(method, f"/v1{path}", **kw)
    if r.is_error:
        raise RuntimeError(f"ShortForge returned {r.status_code}: {r.text[:500]}")
    return r.json()


@mcp.tool()
async def create_short_campaign(
    brand: str, audience: str, source_kind: Literal["description", "url", "podcast"],
    description: str = "", url: str = "",
    platform: Literal["shorts", "tiktok", "reels", "stories"] = "shorts",
    variants: int = 2, target_seconds: int = 20, rights_confirmed: bool = False,
    mode: Literal["solo", "swarm"] = "solo",
) -> dict:
    """Start planning a campaign of short videos. No video is bought at this step.

    mode "swarm" has many agents compete: better choice, several times the AI calls. Use "solo"
    unless the user wants that.

    For "url" and "podcast", ask the user whether they own or may use the content, and set
    rights_confirmed only if they say yes. Use source_kind "description" with `description`, or "url"/"podcast" with a public `url`.
    """
    brief = {"brand": brand, "audience": audience, "source_kind": source_kind, "platform": platform,
             "description": description, "variants": variants, "target_seconds": target_seconds,
             "rights_confirmed": rights_confirmed, "mode": mode}
    if url:
        brief["url"] = url
    return await _api("POST", "/jobs", files={"brief": (None, json.dumps(brief))})


@mcp.tool()
async def get_campaign(campaign_id: str) -> dict:
    """Status, scripts, cost estimate and (when finished) the review link for one campaign."""
    if not campaign_id.isalnum():
        raise ValueError("invalid campaign id")
    return await _api("GET", f"/jobs/{campaign_id}")


@mcp.tool()
async def get_swarm_layers(campaign_id: str) -> dict:
    """For a swarm campaign: each layer's status, quality score, speed and cost."""
    if not campaign_id.isalnum():
        raise ValueError("invalid campaign id")
    return await _api("GET", f"/jobs/{campaign_id}/layers")


@mcp.tool()
async def list_campaigns() -> list[dict]:
    """The 20 most recent campaigns."""
    return await _api("GET", "/jobs")


@mcp.tool()
async def get_insights() -> dict:
    """Which hooks people rated highest. Check this before planning a new campaign."""
    data = await _api("GET", "/insights")
    data.pop("leads", None)  # reviewers' emails don't belong in a model's context
    return data


def main() -> None:
    mcp.run("stdio")


if __name__ == "__main__":
    main()
