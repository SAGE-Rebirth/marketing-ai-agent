"""Turns any supported input into a `Source` (text + optional media)."""
import asyncio
import re
import wave
from pathlib import Path

import httpx
import trafilatura
from lxml import etree
from PIL import Image, ImageOps, UnidentifiedImageError

from ..config import settings
from ..schemas import Brief, Segment, Source
from ..security import UnsafeURL, safe_fetch
from .ffmpeg import SAFE_INPUT, MediaError, probe, run

Image.MAX_IMAGE_PIXELS = 50_000_000  # decompression-bomb guard
MAX_PODCAST_S = 3 * 3600


class InputError(Exception):
    """Something the user can fix. The message is shown to them."""


async def ingest(brief: Brief, files: list[str], work: Path) -> Source:
    work.mkdir(parents=True, exist_ok=True)
    about = brief.description.strip()
    if brief.source_kind == "description":
        return Source(text=about)
    if brief.source_kind == "images":
        if not files:
            raise InputError("upload at least one image")
        return Source(text=about or f"Product images for {brief.brand}.",
                      image_paths=[_clean_image(f, work / f"img{i}.jpg") for i, f in enumerate(files)])
    if brief.source_kind == "podcast" and files:
        return await _audio(files[0], about, work)
    if not brief.url:
        raise InputError("upload an audio/video file or give a podcast URL")
    return await _url(str(brief.url), about, work)


def _clean_image(src: str, dest: Path) -> str:
    try:
        with Image.open(src, formats=("JPEG", "PNG", "WEBP")) as raw:
            im = ImageOps.exif_transpose(raw).convert("RGB")
            im.thumbnail((2160, 2160))
            # Re-encoding drops EXIF, including GPS coordinates.
            im.save(dest, "JPEG", quality=92)
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError) as e:
        raise InputError("one of the images could not be read") from e
    return str(dest)


async def _fetch(url: str, dest: Path) -> str:
    def go():
        with dest.open("wb") as f:
            return safe_fetch(url, f, settings().max_fetch_mb * 1_000_000)
    try:
        return await asyncio.to_thread(go)
    except UnsafeURL as e:
        raise InputError(f"URL refused: {e}") from e
    except httpx.HTTPStatusError as e:
        if e.response.status_code >= 500:
            raise  # their outage: the job retries
        raise InputError(f"that site answered {e.response.status_code}; try another link") from e


async def _url(url: str, about: str, work: Path, depth: int = 0) -> Source:
    raw = work / f"fetched{depth}"
    ctype = await _fetch(url, raw)
    if ctype.startswith(("audio/", "video/")) or ctype == "application/octet-stream":
        return await _audio(str(raw), about, work)
    if "xml" in ctype and depth == 0:
        try:
            parser = etree.XMLParser(resolve_entities=False, no_network=True, load_dtd=False)
            hit = etree.parse(str(raw), parser).find(".//item/enclosure")
        except etree.XMLSyntaxError:
            hit = None
        if hit is not None and hit.get("url"):
            return await _url(hit.get("url"), about, work, depth=1)  # newest episode
    text = trafilatura.extract(raw.read_bytes(), include_comments=False) or ""
    if len(text) < 100:
        raise InputError("could not find readable content at that URL")
    return Source(text=f"{about}\n\n{text}".strip()[: settings().max_source_chars])


MAX_PIXELS = 4096 * 4096  # a small file can decode to enormous frames


async def _audio(path: str, about: str, work: Path) -> Source:
    try:
        info = await probe(path)
    except MediaError as e:
        raise InputError("that file is not a supported audio or video format") from e
    if info["width"] * info["height"] > MAX_PIXELS:
        raise InputError("video resolution is too large; use 4K or less")
    if not info["has_audio"]:
        raise InputError("the file has no audio track")
    if not 5 <= info["duration"] <= MAX_PODCAST_S:
        raise InputError("audio must be between 5 seconds and 3 hours long")
    segs = await transcribe(path, info["duration"], work)
    if not segs:
        raise InputError("no speech was found in the audio")
    kept = condense(segs, settings().max_source_chars - len(about))
    text = "\n".join(f"[{s.start:.1f}-{s.end:.1f}] {s.text}" for s in kept)
    return Source(text=f"{about}\n\n{text}".strip(), segments=segs, media_path=path,
                  media_has_video=info["has_video"])


async def transcribe(path: str, duration: float, work: Path) -> list[Segment]:
    if settings().mode == "mock":
        lines = ["Most teams lose customers in the first week.",
                 "The fix was embarrassingly simple.",
                 "We called every new user on day one.",
                 "Why does nobody talk about this?"]
        n = max(1, int(duration // 5))
        return [Segment(start=i * 5, end=min(duration, i * 5 + 5), text=lines[i % 4]) for i in range(n)]
    wav = work / "speech.wav"
    await run("ffmpeg", "-y", *SAFE_INPUT, "-i", path, "-vn", "-ac", "1", "-ar", "16000",
              "-c:a", "pcm_s16le", str(wav),
              timeout=900)

    def go():
        import numpy as np
        from faster_whisper import WhisperModel
        # Decode it ourselves: faster-whisper 1.2's own decoder breaks on current PyAV releases.
        with wave.open(str(wav)) as w:
            pcm = np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768
        model = WhisperModel(settings().whisper_model, device="cpu", compute_type="int8")
        # vad_filter skips silence: faster, and fewer hallucinated words.
        segs, _ = model.transcribe(pcm, vad_filter=True)
        return [Segment(start=s.start, end=s.end, text=s.text.strip()) for s in segs if s.end > s.start]
    return await asyncio.to_thread(go)


_PUNCHY = re.compile(r"\d|\?|\b(never|nobody|secret|mistake|wrong|truth|actually|because|why|lost|"
                     r"failed|biggest|first|simple|stop|best|worst)\b", re.IGNORECASE)


def condense(segs: list[Segment], max_chars: int, window: float = 45) -> list[Segment]:
    """Fit a long transcript into the token budget by keeping the punchiest windows.

    A free heuristic pass: a 1-hour episode is ~60k characters, and sending all of it on every
    call would dominate LLM cost.
    """
    if sum(len(s.text) + 16 for s in segs) <= max_chars:
        return segs
    groups: dict[int, list[Segment]] = {}
    for s in segs:
        groups.setdefault(int(s.start // window), []).append(s)

    def score(g):
        words = sum(len(s.text.split()) for s in g) or 1
        return sum(len(_PUNCHY.findall(s.text)) for s in g) / words
    kept, used = [], 0
    for g in sorted(groups.values(), key=score, reverse=True):
        size = sum(len(s.text) + 16 for s in g)
        if used + size <= max_chars:
            kept += g
            used += size
    return sorted(kept, key=lambda s: s.start)
