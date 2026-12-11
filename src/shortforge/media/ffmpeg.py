"""ffmpeg/ffprobe wrappers: argument lists only (no shell), timeouts, and locked-down inputs."""
import asyncio
import json
import resource
from pathlib import Path

# An uploaded "video" may really be a playlist that tells ffmpeg to open other files or URLs.
# Whitelisting demuxers and protocols stops that.
SAFE_INPUT = ["-protocol_whitelist", "file",
              "-format_whitelist", "mp3,wav,mov,mp4,m4a,matroska,webm,ogg,flac,aac"]


class MediaError(Exception):
    pass


def _limits() -> None:
    """Runs in the child before exec: a hostile file can't eat the node's CPU or disk."""
    resource.setrlimit(resource.RLIMIT_CPU, (1800, 1800))
    resource.setrlimit(resource.RLIMIT_FSIZE, (4 * 1024**3, 4 * 1024**3))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


async def run(*args: str, timeout: float = 300) -> bytes:
    p = await asyncio.create_subprocess_exec(
        *args, stdin=asyncio.subprocess.DEVNULL,
        preexec_fn=_limits, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(p.communicate(), timeout)
    except (TimeoutError, asyncio.CancelledError) as e:
        p.kill()
        await p.wait()
        if isinstance(e, asyncio.CancelledError):
            raise
        raise MediaError(f"{args[0]} timed out after {timeout:.0f}s") from e
    if p.returncode:
        raise MediaError(f"{args[0]} failed: {err.decode(errors='replace')[-400:]}")
    return out


async def probe(path: str | Path) -> dict:
    """{'duration', 'has_video', 'has_audio', 'width', 'height'}"""
    out = await run("ffprobe", "-v", "error", *SAFE_INPUT, "-show_format", "-show_streams",
                    "-of", "json", str(path), timeout=60)
    d = json.loads(out)
    # Cover art in an MP3 shows up as a video stream; it isn't footage.
    video = next((s for s in d["streams"] if s["codec_type"] == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    return {
        "duration": float(d["format"].get("duration", 0)),
        "has_video": video is not None,
        "has_audio": any(s["codec_type"] == "audio" for s in d["streams"]),
        "width": video["width"] if video else 0,
        "height": video["height"] if video else 0,
    }
