"""Model selection: the LiteLLM gateway in live mode, a scripted model in mock mode."""
import asyncio
import json
import re

from google.adk.models import BaseLlm, LlmResponse
from google.genai import types

from ..config import settings
from ..schemas import Angle, Critique, Findings, ScriptSet, Short, Strategy


def get_model(alias: str | None = None) -> BaseLlm:
    cfg = settings()
    if cfg.mode == "mock":
        return MockLlm(model="mock")
    from google.adk.models.lite_llm import LiteLlm
    # "openai/" = speak the OpenAI protocol to our gateway; the gateway picks the real provider.
    return LiteLlm(model=f"openai/{alias or cfg.llm_model}", api_base=cfg.gateway_url,
                   api_key=cfg.gateway_key.get_secret_value(), timeout=cfg.llm_timeout_s)


def price(model: str | None, tokens_in: int, tokens_out: int) -> float:
    """USD from LiteLLM's maintained price map. Falls back to the configured model's price."""
    if settings().mode == "mock":
        return 0.0
    import litellm
    for name in (model, settings().llm_price_model):
        if not name:
            continue
        try:
            return sum(litellm.cost_per_token(
                model=name, prompt_tokens=tokens_in, completion_tokens=tokens_out))
        except Exception:  # noqa: BLE001, S112 - litellm raises bare Exception for unknown models
            continue
    raise ValueError(f"no price known for {model!r}; set SF_LLM_PRICE_MODEL")


class MockLlm(BaseLlm):
    """Deterministic, schema-valid answers built from the prompt. It proves the plumbing,
    not creative quality."""

    async def generate_content_async(self, llm_request, stream=False):
        prompt = "\n".join(p.text or "" for c in llm_request.contents for p in c.parts or [])
        schema = llm_request.config.response_schema
        if settings().mock_latency_s:
            await asyncio.sleep(settings().mock_latency_s)
        replies = {Strategy: self._strategy, ScriptSet: self._scripts, Critique: self._critique,
                   Findings: self._findings, Angle: self._angle, Short: self._short}
        if schema not in replies:
            text = "Mock mode has no conversational model. Set SF_MODE=live to chat."
            yield LlmResponse(content=types.Content(role="model", parts=[types.Part(text=text)]))
            return
        out = replies[schema](prompt)
        yield LlmResponse(
            content=types.Content(role="model", parts=[types.Part(text=json.dumps(out))]),
            usage_metadata=types.GenerateContentResponseUsageMetadata(
                prompt_token_count=len(prompt) // 4, candidates_token_count=len(json.dumps(out)) // 4))

    @staticmethod
    def _strategy(_):
        return {"audience_insight": "They are short on time.", "core_message": "Show the simple fix.",
                "angles": [{"title": "The contradiction", "hook_pattern": "contradiction",
                            "rationale": "Breaks a belief"}]}

    @staticmethod
    def _scripts(prompt):
        brief = json.loads(re.search(r"<brief>(.*?)</brief>", prompt, re.DOTALL).group(1))
        source = re.search(r"<source>(.*?)</source>", prompt, re.DOTALL).group(1)
        plain = re.sub(r"\[[\d.]+-[\d.]+\]", " ", source)
        quote = " ".join(re.split(r"(?<=[.!?])\s", plain.strip())[0].split()[:12])
        kind = {"podcast": "clip", "images": "image"}.get(brief["source_kind"], "generate")
        if kind == "clip" and "[" not in source:
            kind = "generate"
        secs = max(4.0, brief["target_seconds"] / 3)
        if brief["platform"] == "stories":
            secs = 5.0
        hooks = ["You are fixing the wrong problem.", "Nobody warns you about this.",
                 "Stop doing it the hard way.", "This changes the whole week."]

        def beat(caption, i):
            visual = "generate" if kind == "clip" and i == 2 else kind
            return {"caption": caption, "seconds": secs, "visual": visual,
                    "prompt": f"Scene {i}: a founder at a desk by a window, slow push-in, morning light",
                    "clip_start": 0, "image_index": 0}
        return {"shorts": [{
            "title": f"{brief['brand']}: the simple fix", "hook": hooks[v],
            "beats": [beat("Here is what everyone misses", 0), beat(quote or "The fix is simple", 1),
                      beat("Now it is your turn", 2)],
            "cta": f"Try {brief['brand']}", "post_caption": "What would you change first?",
            "hashtags": ["#marketing"], "source_quotes": [quote]} for v in range(brief["variants"])]}

    @staticmethod
    def _critique(_):
        return {"hook": 4, "clarity": 4, "brand_fit": 4, "faithfulness": 5, "safety": 5, "issues": []}

    @staticmethod
    def _findings(prompt):
        source = re.search(r"<source>(.*?)</source>", prompt, re.DOTALL).group(1)
        lens = re.search(r"Lens: (\w+)", prompt).group(1)
        lines = [x.strip() for x in re.split(r"(?<=[.!?])\s|\[[\d.]+-[\d.]+\]", source) if len(x.strip()) > 8]
        return {"findings": [{"claim": f"On {lens}: {x[:120]}", "quote": x[:200]} for x in lines[:2]]}

    @staticmethod
    def _angle(prompt):
        pattern = re.search(r"using the '([\w-]+)' pattern", prompt).group(1)
        return {"title": f"The {pattern} angle", "hook_pattern": pattern, "rationale": "It breaks a belief."}

    @staticmethod
    def _short(prompt):
        n = int(re.search(r"Draft number (\d+)", prompt).group(1)) - 1
        hooks = ["You are fixing the wrong problem.", "Nobody warns you about this.", "Stop doing it the hard way.",
                 "This changes the whole week.", "Here is the part they skip.", "Your team already knows why."]
        return MockLlm._scripts(prompt)["shorts"][0] | {"hook": hooks[n % len(hooks)]}
