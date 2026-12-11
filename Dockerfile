# syntax=docker/dockerfile:1
FROM python:3.12-slim-bookworm AS build
COPY --from=ghcr.io/astral-sh/uv:0.12.9 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY src src
RUN uv sync --frozen --no-dev --no-editable

FROM build AS build-asr
RUN uv sync --frozen --no-dev --no-editable --extra asr

FROM python:3.12-slim-bookworm AS base
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg && rm -rf /var/lib/apt/lists/* \
 && useradd -u 10001 -m app && mkdir /data && chown app /data # mount a volume here; VOLUME would make unnamed ones
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 SF_DATA_DIR=/data
WORKDIR /app
USER 10001

# Baked in, so a worker never downloads a model at runtime.
FROM build-asr AS whisper
RUN HF_HOME=/opt/hf /app/.venv/bin/python -c "from faster_whisper import WhisperModel as W; W('base', device='cpu', compute_type='int8')"

FROM base AS worker
COPY --from=build-asr /app/.venv /app/.venv
COPY --from=whisper /opt/hf /opt/hf
ENV HF_HOME=/opt/hf HF_HUB_OFFLINE=1
EXPOSE 9100
CMD ["shortforge-worker"]

FROM base AS api
COPY --from=build /app/.venv /app/.venv
EXPOSE 8080 9100
CMD ["shortforge-api"]
