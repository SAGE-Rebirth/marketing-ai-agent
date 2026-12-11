"""Conversational agent: the same product through chat, using our own MCP tools and ADK Skills.

    uv run adk web src/shortforge/agents
"""
import os
import sys

from google.adk import Agent
from google.adk.apps import App
from google.adk.plugins import ToolCallIntegrityPlugin
from google.adk.plugins.reflect_retry_tool_plugin import ReflectAndRetryToolPlugin
from google.adk.skills import load_skill_from_dir
from google.adk.tools import skill_toolset
from google.adk.tools.mcp_tool import McpToolset, StdioConnectionParams
from mcp import StdioServerParameters

from shortforge.agents.governance import Governance
from shortforge.agents.models import get_model
from shortforge.agents.workflow import SKILLS
from shortforge.config import settings

root_agent = Agent(
    name="producer",
    model=get_model(),
    instruction=(
        "You help founders plan short marketing videos. Ask for anything missing: brand, audience, "
        "and a source (a description, a web page or a podcast URL). Check get_insights before a new "
        "campaign. After planning, report the hooks and the cost estimate. You cannot approve "
        "spending: send the user to the ShortForge console for that. Load a skill only if the user "
        "asks for advice on hooks, structure or brand safety."),
    tools=[
        # Open-ended chat can't know up front which skill it needs, so here the model discovers them.
        skill_toolset.SkillToolset(skills=[
            load_skill_from_dir(p.parent) for p in sorted(SKILLS.glob("*/SKILL.md"))]),
        McpToolset(connection_params=StdioConnectionParams(server_params=StdioServerParameters(
            command=sys.executable, args=["-m", "shortforge.mcp_server"],
            # Only what it needs: the server never sees the agent's other secrets.
            env={k: os.environ[k] for k in ("SHORTFORGE_URL", "SHORTFORGE_API_KEY", "PATH")
                 if k in os.environ}))),
    ],
)

app = App(name="producer", root_agent=root_agent, plugins=[
    Governance(),
    # Stamps each stored tool call, so editing the session store can't change what gets run.
    ToolCallIntegrityPlugin(secret_key=settings().signing_key.get_secret_value().encode()),
    ReflectAndRetryToolPlugin(max_retries=2),
])
