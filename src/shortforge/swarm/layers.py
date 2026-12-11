"""The swarm's layers, as data. Everything that differs between layers is in this table; the
orchestrator and the activities treat them all alike."""
from dataclasses import dataclass

PATTERNS = ("contradiction", "cost", "open-loop", "callout", "specific-number")
LENSES = {
    "pains": "what frustrates this audience today, in their own terms",
    "proof": "evidence: results, specifics, anything that makes a claim believable",
    "objections": "why this audience would doubt or ignore this",
    "moments": "short vivid stories or turning points that would open a video well",
}


@dataclass(frozen=True)
class Layer:
    name: str
    does: str
    quorum: float       # share of agents that must succeed for the layer to pass
    min_score: float    # layer evaluation below this fails the job
    can_pause: bool     # a person may ask to review this layer's output


LAYERS = (
    Layer("research", "find facts in the source, from four angles", 0.5, 0.5, True),
    Layer("strategy", "pitch competing angles", 0.34, 0.34, True),
    Layer("writing", "draft competing scripts", 0.5, 0.5, True),
    Layer("review", "score every draft with a panel of three", 0.5, 0.0, False),
)
BY_NAME = {x.name: x for x in LAYERS}


def size(layer: str, variants: int, drafts: int = 0) -> int:
    """How many agents a layer launches."""
    return {"research": len(LENSES), "strategy": 3, "writing": min(6, variants * 2), "review": drafts}[layer]
