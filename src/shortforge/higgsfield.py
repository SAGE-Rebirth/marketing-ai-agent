"""Higgsfield REST client, plus a mock with the same interface.

REST rather than Higgsfield's hosted MCP server: that one needs an interactive browser sign-in,
which a headless worker cannot do, and REST gives idempotency keys and a price-estimate endpoint.
"""
import asyncio
import hashlib
import math
import random
import time
from pathlib import Path
from typing import Protocol

import httpx
import structlog

from .config import settings
from .coordination import Deferred, breaker_check, breaker_record
from .media.ffmpeg import run
from .security import safe_fetch
from .telemetry import TOOL_CALLS

log = structlog.get_logger("higgsfield")
MIN_SECONDS, MAX_SECONDS = 4, 30  # Seedance 2.5 duration limits


class ProviderError(Exception):
    """The request itself is wrong; retrying it would fail the same way."""


class GenerationFailed(Exception):
    """The request was accepted but ended as failed/nsfw/canceled. Higgsfield does not charge these."""
    def __init__(self, status: str):
        self.status = status
        super().__init__(status)


class VideoProvider(Protocol):
    async def estimate(self, endpoint: str, payload: dict) -> float: ...
    async def submit(self, endpoint: str, payload: dict, key: str) -> str: ...
    async def wait(self, request_id: str) -> str: ...
    async def peek(self, request_id: str) -> str: ...
    async def upload(self, path: Path) -> str: ...
    async def download(self, url: str, dest: Path) -> None: ...


def build_request(visual: str, prompt: str, seconds: float, image_url: str = "") -> tuple[str, dict]:
    cfg = settings()
    payload = {
        "prompt": prompt,
        "duration": min(MAX_SECONDS, max(MIN_SECONDS, math.ceil(seconds))),
        "resolution": cfg.video_resolution,
        "generate_audio": True,
    }
    if visual == "image":
        return f"{cfg.video_model}/image-to-video", {**payload, "image_url": image_url}
    return f"{cfg.video_model}/text-to-video", {**payload, "aspect_ratio": "9:16"}


class Higgsfield:
    def __init__(self, transport: httpx.AsyncBaseTransport | None = None, *, backoff: float = 1.0,
                 poll: float = 5.0, max_tries: int = 5):
        cfg = settings()
        self._http = httpx.AsyncClient(
            base_url=cfg.higgsfield_url, transport=transport, timeout=httpx.Timeout(60, connect=10),
            headers={"Authorization": f"Key {cfg.higgsfield_key.get_secret_value()}"})
        self._backoff, self._poll, self._tries = backoff, poll, max_tries
        self._timeout = cfg.video_timeout_s

    async def _call(self, op: str, method: str, url: str, **kw) -> dict:
        """Retries only what the docs call retryable: network errors, 429 and 5xx.

        If Higgsfield stays unavailable, or our account needs attention (401 bad key, 403 no
        balance, 423 model blocked), the job is deferred rather than failed: it isn't its fault.
        """
        last = ""
        if op in ("estimate", "submit"):
            breaker_check("higgsfield")
        for attempt in range(self._tries):
            delay = self._backoff * 2**attempt * random.uniform(0.5, 1.0)
            try:
                r = await self._http.request(method, url, **kw)
            except httpx.TransportError as e:
                last = type(e).__name__
            else:
                if r.is_success:
                    TOOL_CALLS.labels(f"higgsfield.{op}", "ok").inc()
                    if op in ("estimate", "submit"):
                        breaker_record("higgsfield", True)
                    return r.json()
                last = f"HTTP {r.status_code}"
                log.warning("higgsfield_error", op=op, status=r.status_code, attempt=attempt,
                            correlation_id=r.headers.get("x-correlation-id"))
                if r.status_code == 429:
                    try:
                        delay = min(120.0, float(r.headers.get("retry-after", delay)))
                    except ValueError:
                        pass
                elif r.status_code in (401, 403, 423):
                    TOOL_CALLS.labels(f"higgsfield.{op}", "account").inc()
                    breaker_record("higgsfield", False)
                    raise Deferred(f"Higgsfield account problem ({last})", 300)
                elif r.status_code < 500:
                    TOOL_CALLS.labels(f"higgsfield.{op}", "rejected").inc()
                    raise ProviderError(f"Higgsfield rejected {op}: {last}")
            if attempt < self._tries - 1:
                await asyncio.sleep(delay)
        TOOL_CALLS.labels(f"higgsfield.{op}", "unavailable").inc()
        breaker_record("higgsfield", False)
        raise Deferred(f"Higgsfield {op} unavailable after {self._tries} tries ({last})")

    async def estimate(self, endpoint, payload):
        return float((await self._call("estimate", "POST", f"/estimate/{endpoint}", json=payload))["usd"])

    async def submit(self, endpoint, payload, key):
        r = await self._call("submit", "POST", f"/{endpoint}", json=payload,
                             headers={"Idempotency-Key": key})
        return r["request_id"]

    async def wait(self, request_id):
        deadline = time.monotonic() + self._timeout
        while time.monotonic() < deadline:
            r = await self._call("status", "GET", f"/requests/{request_id}/status")
            if r["status"] == "completed":
                return r["video"]["url"]
            if r["status"] in ("failed", "nsfw", "canceled"):
                raise GenerationFailed(r["status"])
            await asyncio.sleep(self._poll * random.uniform(0.8, 1.2))
        raise TimeoutError(f"generation {request_id} still running after {self._timeout:.0f}s")

    async def peek(self, request_id):
        return (await self._call("status", "GET", f"/requests/{request_id}/status"))["status"]

    async def upload(self, path):
        up = await self._call("upload", "POST", "/files/generate-upload-url",
                              json={"content_type": "image/jpeg"})
        # Fresh client: our credentials must not reach the storage host.
        async with httpx.AsyncClient(timeout=60) as c:
            r = await c.put(up["upload_url"], content=path.read_bytes(), headers=up["upload_headers"])
            r.raise_for_status()
        return up["public_url"]

    async def download(self, url, dest):
        tmp = dest.with_suffix(".part")

        def fetch():
            with tmp.open("wb") as f:
                safe_fetch(url, f, 500_000_000)
            tmp.replace(dest)
        await asyncio.to_thread(fetch)


class MockHiggsfield:
    """Offline stand-in: renders an animated gradient so the whole pipeline runs for $0."""
    USD_PER_SECOND = 0.05  # made-up price, so estimates and budgets behave realistically

    async def estimate(self, endpoint, payload):
        return round(payload["duration"] * self.USD_PER_SECOND, 4)

    async def submit(self, endpoint, payload, key):
        return f"mock-{payload['duration']}-{key}"

    async def wait(self, request_id):
        return request_id

    async def peek(self, request_id):
        return "completed"

    async def upload(self, path):
        return f"https://mock.invalid/{path.name}"

    async def download(self, url, dest):
        _, secs, key = url.split("-", 2)
        h = hashlib.sha256(key.encode()).hexdigest()
        await run("ffmpeg", "-y", "-f", "lavfi", "-i",
                  f"gradients=s=720x1280:r=30:d={secs}:c0=0x{h[:6]}:c1=0x{h[6:12]}:speed=0.03",
                  "-f", "lavfi", "-i", f"sine=f={160 + int(h[:2], 16)}:d={secs}", "-filter:a",
                  "volume=0.05", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                  "-c:a", "aac", "-shortest", str(dest))


def provider() -> VideoProvider:
    return Higgsfield() if settings().mode == "live" else MockHiggsfield()
