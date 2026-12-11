"""Efficiency benchmark. Free and offline: measures our own overhead, not model or provider speed.

    uv run python evals/benchmark.py
"""
import asyncio
import json
import os
import statistics as st
import tempfile
import time
from pathlib import Path
from typing import ClassVar

import litellm
from run import HERE, load

from shortforge.agents.models import MockLlm
from shortforge.agents.workflow import create_plan
from shortforge.higgsfield import MockHiggsfield, build_request
from shortforge.media.ingest import condense
from shortforge.media.render import Caption, Clip, chunk, render
from shortforge.pipeline import shot_key
from shortforge.schemas import Segment

PRICE = "gemini/gemini-flash-latest"


def tok(text: str) -> int:
    return len(text) // 4  # rough, provider-neutral


class Meter(MockLlm):
    calls: ClassVar[list] = []

    async def generate_content_async(self, llm_request, stream=False):
        tin = tok(str(llm_request.config.system_instruction or "")
                  + "".join(p.text or "" for c in llm_request.contents for p in c.parts))
        async for r in super().generate_content_async(llm_request):
            self.calls.append((tin, tok(r.content.parts[0].text)))
            yield r


async def main() -> None:
    cases = [c for c in json.loads((HERE / "cases.json").read_text()) if not c.get("attack")]
    over, tin, tout, shots, paid = [], [], [], 0, 0
    for c in cases:
        brief, source = load(c)
        m = Meter(model="m")
        Meter.calls.clear()
        t = time.perf_counter()
        plan = await create_plan(brief, source, model=m)
        over.append((time.perf_counter() - t) * 1000)
        tin.append(sum(x for x, _ in m.calls))
        tout.append(sum(x for _, x in m.calls))
        beats = [b for s in plan.shorts for b in s.beats if b.visual != "clip"]
        for b in beats:
            build_request(b.visual, b.prompt, b.seconds)
        shots += len(beats)
        paid += len({shot_key("j", b) for b in beats})
    usd = sum(litellm.cost_per_token(model=PRICE, prompt_tokens=int(st.mean(tin)),
                                     completion_tokens=int(st.mean(tout))))
    hour = [Segment(start=i, end=i + 4, text="so we talked about the plan and then we moved on")
            for i in range(0, 3600, 2)]
    full, kept = (sum(len(s.text) + 16 for s in x) for x in (hour, condense(hour, 24_000)))

    with tempfile.TemporaryDirectory() as d:
        w = Path(d)
        await MockHiggsfield().download("mock-8-abc", w / "a.mp4")
        clips = [Clip(8, [*chunk("Most teams lose customers in the very first week", 0, 8),
                          Caption(0, 3, "You are fixing the wrong problem", "hook")], str(w / "a.mp4"))
                 for _ in range(3)]
        times = []
        for i in range(3):
            t = time.perf_counter()
            await render(clips, w / f"o{i}.mp4", w / f"w{i}")
            times.append(time.perf_counter() - t)
        size = (w / "o0.mp4").stat().st_size / 1e6
    print(f"""cpu cores                         {os.cpu_count()}
agent graph overhead (median)     {st.median(over):.0f} ms per plan
LLM calls per clean plan          3
LLM tokens per plan (est.)        {st.mean(tin):.0f} in / {st.mean(tout):.0f} out
LLM cost per plan (est.)          ${usd:.4f} at LiteLLM's {PRICE} price
1-hour transcript sent            {kept / full:.0%} of characters ({tok('x' * full):,} -> {tok('x' * kept):,} tokens per call)
shots bought / shots shown        {paid} / {shots} (mock writer; a real one may share fewer)
render 24s of 1080x1920           {st.median(times):.1f} s ({24 / st.median(times):.1f}x real time), {size:.1f} MB""")


if __name__ == "__main__":
    asyncio.run(main())
