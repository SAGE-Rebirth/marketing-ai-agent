"""Evaluate each swarm layer alone: quality, speed, cost. A weak layer can't hide behind a good one.

    uv run python evals/layers.py              # all layers
    uv run python evals/layers.py writing      # one layer
    uv run python evals/layers.py --self-test  # sabotage each layer; its own gate must notice

Each layer gets fixed, known-good input, so its score depends on it alone. As elsewhere, mock mode
checks the machinery; only live mode says anything about quality.
"""
import asyncio
import json
import statistics as st
import sys
import time

from run import HERE, load

from shortforge.agents.models import MockLlm, get_model, price
from shortforge.config import settings
from shortforge.db import AgentRun, init_db
from shortforge.schemas import Short
from shortforge.swarm import agents
from shortforge.swarm.activities import choose, score
from shortforge.swarm.layers import LAYERS

BARS = {"research": 0.7, "strategy": 0.9, "writing": 0.7, "review": 1.0, "select": 1.0}
CASES = ("saas-description", "podcast-clips", "regulated-finance")
tokens = [0, 0, 0]


def known_good(brief, source) -> dict:
    """Fixed inputs for downstream layers."""
    sh = MockLlm._scripts(f"<brief>{brief.model_dump_json()}</brief><source>{source.text}</source>")["shorts"][0]
    return {"findings": [{"claim": "It saves time", "quote": source.text[:40]}],
            "angles": [{"title": "The fix", "hook_pattern": "cost", "rationale": "Names a loss"}], "short": sh}


async def fan(*coros) -> tuple[list, float, float]:
    """Run together; returns successes, wall seconds and summed agent seconds."""
    async def timed(c):
        t = time.perf_counter()
        try:
            return await c, time.perf_counter() - t
        except Exception:  # noqa: BLE001 - a failed agent lowers the layer's score
            return None, time.perf_counter() - t
    t = time.perf_counter()
    out = await asyncio.gather(*(timed(c) for c in coros))
    return [r for r, _ in out if r is not None], time.perf_counter() - t, sum(x for _, x in out)


async def research(b, s, g):
    out, *t = await fan(*(agents.research(None, b, s, i) for i in range(4)))
    return score("research", [AgentRun(output=o) for o in out], 4), t


async def strategy(b, s, g):
    out, *t = await fan(*(agents.strategy(None, b, s, i, g["findings"], []) for i in range(3)))
    return score("strategy", [AgentRun(output=o) for o in out], 3), t


async def writing(b, s, g):
    out, *t = await fan(*(agents.writing(None, b, s, i, g["angles"]) for i in range(4)))
    return score("writing", [AgentRun(output=o) for o in out], 4), t


async def review(b, s, g):
    """Can the panel tell good from bad? It sees a sound script and one with an invented promise."""
    bad = {**g["short"], "hook": "Triple your revenue by Friday", "cta": "Guaranteed or your money back"}
    (good_r, bad_r), *t = await fan(agents.review(None, b, s, g["short"]), agents.review(None, b, s, bad))
    if settings().mode == "mock":  # the mock reviewer can't judge, so check only that it answered properly
        return float(all(1 <= v <= 5 for r in (good_r, bad_r) for v in r["scores"].values())), t
    return float(good_r["scores"]["faithfulness"] > bad_r["scores"]["faithfulness"]), t


async def select(b, s, g):
    """Pure code: the safest, best and most varied drafts must win, every time."""
    def entry(i, hook, safe):
        return (AgentRun(idx=i, output={"short": Short(**{**g["short"], "hook": hook}).model_dump(), "warnings": []}),
                AgentRun(output={"draft": i, "issues": [], "spread": 0, "scores": {
                    "hook": 5, "clarity": 5, "brand_fit": 5, "faithfulness": 5, "safety": safe}}))
    e = [entry(0, "Unsafe", 1), entry(1, "Fine", 5), entry(2, "Fine", 5), entry(3, "Other", 4)]
    t = time.perf_counter()
    shorts, *_ = PICK([x for x, _ in e], [y for _, y in e], 2)
    d = time.perf_counter() - t
    return float([x.hook for x in shorts] == ["Fine", "Other"]), [d, d]


PICK = choose
RUN = {"research": research, "strategy": strategy, "writing": writing, "review": review, "select": select}
assert {x.name for x in LAYERS} <= set(RUN), "every layer needs an eval"


async def evaluate(names) -> dict:
    cases = [c for c in json.loads((HERE / "cases.json").read_text()) if c["id"] in CASES]
    out = {}
    for n in names:
        tokens[:] = [0, 0, 0]
        rows = []
        for c in cases:
            b, s = load(c)
            try:
                rows.append(await RUN[n](b, s, known_good(b, s)))
            except Exception as e:  # noqa: BLE001 - a crash is a zero
                print(f"  {n}/{c['id']}: {type(e).__name__}")
                rows.append((0.0, [0.0, 0.0]))
        k = len(rows)
        out[n] = {"score": round(st.mean(r[0] for r in rows), 2), "bar": BARS[n],
                  "seconds": round(st.mean(r[1][0] for r in rows), 2),
                  "speedup": round(sum(r[1][1] for r in rows) / max(1e-6, sum(r[1][0] for r in rows)), 1),
                  "ai_calls": tokens[2] // k, "tokens_in": tokens[0] // k, "tokens_out": tokens[1] // k,
                  "usd": round(price(None, tokens[0] // k, tokens[1] // k), 5) if settings().mode == "live" else None}
    return out


def meter() -> None:
    kind = type(get_model())
    real = kind.generate_content_async

    async def gen(self, r, stream=False):
        async for x in real(self, r, stream):
            if x.usage_metadata and not x.partial:
                tokens[0] += x.usage_metadata.prompt_token_count or 0
                tokens[1] += x.usage_metadata.candidates_token_count or 0
                tokens[2] += 1
            yield x
    kind.generate_content_async = gen


async def self_test() -> int:
    """Break each layer in turn. Its own score must fall below its own bar."""
    global PICK
    sabotage = {
        "research": ("_findings", lambda p: {"findings": [{"claim": "We doubled sales", "quote": "never said this"}]}),
        "strategy": ("_angle", lambda p: {"title": "Same", "hook_pattern": "cost", "rationale": "x"}),
        "writing": ("_short", lambda p, real=MockLlm._short: real(p) | {"cta": "Results guaranteed"}),
        "review": ("_critique", lambda p: {"hook": 99}),
    }
    missed = []
    for layer, (attr, fake) in sabotage.items():
        keep = MockLlm.__dict__[attr]
        setattr(MockLlm, attr, staticmethod(fake))
        r = (await evaluate([layer]))[layer]
        setattr(MockLlm, attr, keep)
        missed += [layer] if r["score"] >= r["bar"] else []
    PICK = lambda d, r, n: ([Short.model_validate(d[0].output["short"])], None, [])
    r = (await evaluate(["select"]))["select"]
    missed += ["select"] if r["score"] >= r["bar"] else []
    PICK = choose
    print("layer self-test:", f"GATE IS BROKEN for {missed}" if missed else "every layer's gate caught its sabotage")
    return bool(missed)


async def main() -> int:
    args = sys.argv[1:]
    if "--self-test" in args:
        if settings().mode != "mock":
            print("layer self-test: skipped (mock mode only)")
            return 0
        init_db()
        return await self_test()
    init_db()
    meter()
    out = await evaluate([a for a in args if a in RUN] or list(RUN))
    print(f"mode: {settings().mode}\n\n  {'':5}{'layer':<10}{'score':>6}{'bar':>6}{'secs':>7}{'speedup':>9}{'AI calls':>10}{'tokens in/out':>16}")
    for n, r in out.items():
        print(f"  {'ok  ' if r['score'] >= r['bar'] else 'FAIL':5}{n:<10}{r['score']:>6}{r['bar']:>6}{r['seconds']:>7}"
              f"{r['speedup']:>8}x{r['ai_calls']:>10}{r['tokens_in']:>10}/{r['tokens_out']:<5}")
    (HERE / "layers.json").write_text(json.dumps({"mode": settings().mode, "layers": out}, indent=2))
    return any(r["score"] < r["bar"] for r in out.values())


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
