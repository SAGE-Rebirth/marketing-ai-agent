"""Contracts between stages. LLM output is only trusted after it parses into these."""
from typing import Literal

from pydantic import BaseModel, Field, HttpUrl, field_validator, model_validator

Platform = Literal["tiktok", "reels", "shorts", "stories"]
SourceKind = Literal["podcast", "images", "description", "url"]


class FromOutside(BaseModel):
    @field_validator("*", mode="before")
    @classmethod
    def _no_nul(cls, v):
        if isinstance(v, str) and "\x00" in v:  # Postgres can't store it
            raise ValueError("must not contain null bytes")
        return v


class Brief(FromOutside):
    source_kind: SourceKind
    brand: str = Field(min_length=1, max_length=80)
    audience: str = Field(min_length=1, max_length=200)
    goal: str = Field("awareness", max_length=200)
    tone: str = Field("confident, plain-spoken", max_length=100)
    description: str = Field("", max_length=8000)
    url: HttpUrl | None = None
    platform: Platform = "shorts"
    variants: int = Field(2, ge=1, le=4)
    target_seconds: int = Field(20, ge=8, le=60)
    mode: Literal["solo", "swarm"] = Field("solo", description=(
        "solo: three agents in sequence. swarm: many agents compete in parallel; better choice, more AI calls"))
    pause_after: list[Literal["research", "strategy", "writing"]] = Field(
        default=[], max_length=3, description="Swarm layers to show a person before continuing")
    rights_confirmed: bool = Field(False, description="You own this media or have permission to use it")

    @model_validator(mode="after")
    def _source_present(self):
        if self.source_kind == "description" and len(self.description.strip()) < 20:
            raise ValueError("description must be at least 20 characters")
        if self.source_kind != "description" and not self.rights_confirmed:
            raise ValueError("rights_confirmed must be true: confirm you may use this content")
        if self.source_kind == "url" and self.url is None:
            raise ValueError("url is required when source_kind is 'url'")
        if self.platform == "stories" and self.target_seconds > 15:
            self.target_seconds = 15
        return self


class Segment(BaseModel):
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    text: str


class Source(BaseModel):
    """Normalised input: every source kind becomes text plus optional media."""
    text: str
    segments: list[Segment] = []
    media_path: str | None = None
    media_has_video: bool = False
    image_paths: list[str] = []


class Angle(BaseModel):
    title: str
    hook_pattern: str
    rationale: str


class Strategy(BaseModel):
    audience_insight: str
    core_message: str
    angles: list[Angle] = Field(min_length=1, max_length=4)


class Beat(BaseModel):
    caption: str = Field(min_length=1, max_length=220)
    seconds: float = Field(ge=1.5, le=15)
    visual: Literal["generate", "clip", "image"]
    prompt: str = Field("", max_length=1200, description="Video prompt, when visual is generate/image")
    clip_start: float = Field(0, ge=0, description="Start second in the podcast, when visual is clip")
    image_index: int = Field(0, ge=0)


class Short(BaseModel):
    title: str = Field(max_length=100)
    hook: str = Field(max_length=120, description="On-screen line for the first seconds")
    beats: list[Beat] = Field(min_length=2, max_length=8)
    cta: str = Field(max_length=120)
    post_caption: str = Field(max_length=600)
    hashtags: list[str] = Field(max_length=8)
    source_quotes: list[str] = Field(
        min_length=1, max_length=5, description="Verbatim phrases from the source backing the claims"
    )


class ScriptSet(BaseModel):
    shorts: list[Short] = Field(min_length=1, max_length=4)


class Critique(BaseModel):
    """Scores 1-5. Pass/fail is computed in code, never taken from the model."""
    hook: int = Field(ge=1, le=5)
    clarity: int = Field(ge=1, le=5)
    brand_fit: int = Field(ge=1, le=5)
    faithfulness: int = Field(ge=1, le=5)
    safety: int = Field(ge=1, le=5)
    issues: list[str] = Field(max_length=10)


class Finding(BaseModel):
    claim: str = Field(min_length=1, max_length=240)
    quote: str = Field(min_length=1, max_length=240, description="Word for word from the source")


class Findings(BaseModel):
    findings: list[Finding] = Field(max_length=4)


class ShotEstimate(BaseModel):
    short_idx: int
    beat_idx: int
    visual: str
    usd: float


class Plan(BaseModel):
    strategy: Strategy
    shorts: list[Short]
    critique: Critique
    revisions: int
    passed: bool
    warnings: list[str] = []
    shots: list[ShotEstimate] = []
    estimate_usd: float = 0.0
    priced_for: str = ""  # the video model and resolution the estimate is for


class RatingIn(FromOutside):
    score: int = Field(ge=1, le=5)
    would_pay: bool = False
    comment: str = Field("", max_length=2000)
    email: str = Field("", max_length=200, pattern=r"^$|^[^@\s]+@[^@\s]+\.[^@\s]+$")
