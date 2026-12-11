"""ffmpeg composition: 1080x1920, burned-in captions, normalised loudness.

Captions are Pillow PNGs overlaid by time, so any stock ffmpeg works (no libass/drawtext build)
and user text never enters ffmpeg's filter syntax.
"""
from dataclasses import dataclass, field
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from .ffmpeg import SAFE_INPUT, MediaError, probe, run

W, H, FPS = 1080, 1920, 30


@dataclass
class Caption:
    start: float
    end: float
    text: str
    style: str = "body"  # body | hook | cta


@dataclass
class Clip:
    seconds: float
    captions: list[Caption] = field(default_factory=list)
    path: str | None = None  # None -> gradient card
    start: float = 0.0


def chunk(text: str, start: float, end: float, words: int = 4) -> list[Caption]:
    """Split into short phrases, each on screen in proportion to its length."""
    toks = text.split()
    parts = [" ".join(toks[i:i + words]) for i in range(0, len(toks), words)]
    total = sum(map(len, parts)) or 1
    out, t = [], start
    for p in parts:
        d = (end - start) * len(p) / total
        out.append(Caption(round(t, 3), round(t + d, 3), p))
        t += d
    return out


# (font size, vertical centre, text, box). Kept clear of the top ~12% and bottom ~25%, where
# vertical apps draw their own buttons and captions.
_STYLE = {"body": (78, 0.62, "white", (0, 0, 0, 170)),
          "hook": (96, 0.24, "black", (255, 224, 51, 255)),
          "mark": (36, 0.05, "white", (0, 0, 0, 110)),
          "cta": (72, 0.42, "black", (255, 255, 255, 255))}


def caption_png(c: Caption, dest: Path) -> None:
    size, cy, fg, bg = _STYLE[c.style]
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    while True:
        font = ImageFont.load_default(size=size)
        lines, line = [], ""
        for w in c.text.split():
            trial = f"{line} {w}".strip()
            if line and d.textlength(trial, font=font) > W - 220:
                lines.append(line)
                line = w
            else:
                line = trial
        lines.append(line)
        if size <= 36 or (len(lines) <= 5
                          and max(d.textlength(x, font=font) for x in lines) <= W - 180):
            break
        size -= 8
    lh = int(size * 1.3)
    y = int(H * cy - lh * len(lines) / 2)
    for ln in lines:
        tw = d.textlength(ln, font=font)
        x = (W - tw) / 2
        d.rounded_rectangle((x - 28, y, x + tw + 28, y + lh), 18, fill=bg)
        d.text((W / 2, y + lh / 2), ln, font=font, fill=fg, anchor="mm",
               stroke_width=1, stroke_fill=fg)
        y += lh
    img.save(dest)


async def _segment(clip: Clip, dest: Path) -> None:
    secs = f"{clip.seconds:.3f}"
    info = await probe(clip.path) if clip.path else {"has_video": False, "has_audio": False}
    inputs: list[str] = []
    if clip.path:
        inputs += ["-ss", f"{clip.start:.3f}", "-t", secs, *SAFE_INPUT, "-i", clip.path]
    else:
        inputs += ["-f", "lavfi", "-t", secs, "-i", "anullsrc=r=48000:cl=stereo"]
    fit = f"scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},fps={FPS},setsar=1"
    n = 1
    if info["has_video"]:
        # Hold the last frame if the footage runs short.
        graph = [f"[0:v]{fit},tpad=stop_mode=clone:stop_duration={secs}[v0]"]
    else:
        inputs += ["-f", "lavfi", "-t", secs, "-i",
                   f"gradients=s={W}x{H}:r={FPS}:c0=0x1b1035:c1=0x5b3df5:speed=0.02"]
        n = 2
        if clip.path:  # audio-only podcast: show its waveform
            graph = [f"[0:a]showwaves=s={W}x360:mode=cline:rate={FPS}:colors=white@0.8[w]",
                     "[1:v][w]overlay=0:(H-h)/2,setsar=1[v0]"]
        else:
            graph = ["[1:v]setsar=1[v0]"]
    if info["has_audio"] or not clip.path:
        audio = "[0:a]"
    else:
        inputs += ["-f", "lavfi", "-t", secs, "-i", "anullsrc=r=48000:cl=stereo"]
        audio, n = f"[{n}:a]", n + 1
    graph.append(f"{audio}aresample=48000,aformat=channel_layouts=stereo,apad[a]")
    for i, c in enumerate(clip.captions):
        png = dest.with_name(f"{dest.stem}-c{i}.png")
        caption_png(c, png)
        inputs += ["-i", str(png)]
        graph.append(f"[v{i}][{n + i}:v]overlay=0:0:"
                     f"enable='gte(t,{c.start:.3f})*lt(t,{c.end:.3f})'[v{i + 1}]")
    await run("ffmpeg", "-y", "-v", "error", *inputs, "-filter_complex", ";".join(graph),
              "-map", f"[v{len(clip.captions)}]", "-map", "[a]", "-t", secs, "-r", str(FPS),
              "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-pix_fmt", "yuv420p",
              "-c:a", "aac", "-ar", "48000", "-ac", "2", str(dest))


async def render(clips: list[Clip], dest: Path, work: Path) -> dict:
    """Returns the QA report. Raises MediaError if the result isn't publishable."""
    work.mkdir(parents=True, exist_ok=True)
    parts = []
    for i, c in enumerate(clips):
        p = work / f"seg{i}.mp4"
        await _segment(c, p)
        parts.append(p)
    lst = work / "list.txt"
    lst.write_text("".join(f"file '{p.name}'\n" for p in parts))
    tmp = work / "final.mp4"
    # Video is stream-copied (no second encode); audio is levelled to -14 LUFS.
    await run("ffmpeg", "-y", "-v", "error", "-f", "concat", "-i", str(lst), "-c:v", "copy",
              "-af", "loudnorm=I=-14:TP=-1.5:LRA=11", "-ar", "48000", "-c:a", "aac",
              "-movflags", "+faststart", str(tmp))
    qa = await probe(tmp)
    want = sum(c.seconds for c in clips)
    if (qa["width"], qa["height"]) != (W, H) or not qa["has_audio"] or abs(qa["duration"] - want) > 1:
        raise MediaError(f"QA failed: {qa}, expected {W}x{H}, {want:.1f}s with audio")
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp.replace(dest)
    return qa
